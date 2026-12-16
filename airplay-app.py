#!/usr/bin/env python3
# airplay-app.py — AirPlay Drop desktop app.
# A frameless WebKit window (pywebview) rendering ui.html; all playback,
# discovery, auth and transcoding logic lives in airplay-play.py (imported
# below as `core`). Run:  python3 airplay-app.py [optional video file]

import atexit
import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import webview

# where our files live: next to this script, or inside the frozen .app bundle
BASE = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))

# import the engine despite the hyphen in its filename
_spec = importlib.util.spec_from_file_location('core', BASE / 'airplay-play.py')
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

CONFIG = Path.home() / '.airplay-drop.json'
THUMBS = Path.home() / '.airplay-drop-thumbs'
VIDEO_EXTS = ('.mkv', '.mp4', '.avi', '.mov', '.m4v', '.webm', '.ts', '.wmv', '.flv')
VIDEO_TYPES = ('Video files (*.mkv;*.mp4;*.avi;*.mov;*.m4v;*.webm;*.ts;*.wmv;*.flv)',
               'All files (*.*)')


def load_config():
  try:
    return json.loads(CONFIG.read_text())
  except (OSError, ValueError):
    return {}


def save_config(cfg):
  try:
    CONFIG.write_text(json.dumps(cfg))
  except OSError:
    pass


def thumb_path(path):
  return THUMBS / (hashlib.md5(str(path).encode()).hexdigest() + '.jpg')


def thumb_uri(path):
  t = thumb_path(path)
  if t.exists():
    return 'data:image/jpeg;base64,' + base64.b64encode(t.read_bytes()).decode()
  return None


class Api:
  def __init__(self):
    self.cfg = load_config()
    core.airplay_request.password = self.cfg.get('password')
    self.window = None
    self.devices = []      # [(name, ip, port)]
    self.device = None
    self.file = None       # Path of the loaded video
    self.playing = False
    self.paused = False
    self.server = None
    self.transcoder = None
    self.offset = 0.0      # seconds cut off the front in live mode (Smooth / Subtitles)
    self.opts = {}         # the last play() options, for a restart after a seek
    self.total = 0.0
    self._save_tick = 0

  # ---------- window ----------

  def win_close(self):
    # return from the JS bridge immediately: do teardown (which makes a
    # network call to the receiver) and destroy() on a worker thread, so a
    # slow/absent receiver can't freeze the window, and destroy() isn't
    # called from inside a bridge handler (a pywebview deadlock on macOS).
    self.playing = False  # stop the JS poll loop from issuing more requests
    threading.Thread(target=self._teardown_and_close, daemon=True).start()

  def _teardown_and_close(self):
    try:
      self.stop()
    except Exception:
      pass
    save_config(self.cfg)
    self.window.destroy()

  def win_minimize(self):
    self.window.minimize()

  def win_drag(self):
    # mousedown on the title areas (ui.html). pywebview's own drag regions place
    # the window from the page's screenX/Y, which on macOS lands it away from
    # the cursor (other displays, display origins), so instead the window follows
    # the real mouse in Cocoa's own coordinates until the button is released.
    # Its own thread: a bridge handler must never block (window freeze).
    threading.Thread(target=self._follow_mouse, daemon=True).start()

  def _follow_mouse(self):
    import time
    import AppKit
    from PyObjCTools import AppHelper
    win = self.window.native
    start, origin = AppKit.NSEvent.mouseLocation(), win.frame().origin
    while AppKit.NSEvent.pressedMouseButtons() & 1:
      m = AppKit.NSEvent.mouseLocation()
      AppHelper.callAfter(win.setFrameOrigin_, AppKit.NSPoint(
        origin.x + m.x - start.x, origin.y + m.y - start.y))
      time.sleep(1 / 120)

  # ---------- boot / devices ----------

  def boot(self):
    last = self.cfg.get('last_file')
    file_info = None
    if last and Path(last).exists():
      file_info = self.set_file(last, add_history=False)
    return {'recent': self.recent(), 'file': file_info,
            'smooth': bool(self.cfg.get('smooth'))}

  def scan(self):
    self.devices = core.discover()
    selected = -1
    for i, (n, _, _) in enumerate(self.devices):
      if n == self.cfg.get('device'):
        selected = i
        break
    if selected < 0 and self.devices:
      selected = 0
    self.device = self.devices[selected] if selected >= 0 else None
    return {'devices': [{'name': n, 'ip': ip} for n, ip, _ in self.devices],
            'selected': selected}

  def select_device(self, i):
    self.device = self.devices[i]

  # ---------- files ----------

  def browse(self):
    picked = self.window.create_file_dialog(
      webview.OPEN_DIALOG, allow_multiple=False, file_types=VIDEO_TYPES)
    return self.set_file(picked[0]) if picked else None

  def set_file(self, path, add_history=True):
    src = Path(path)
    if not src.exists():
      return {'error': f'File not found: {src.name}'}
    eps = [src]
    if src.is_dir():
      # a dropped series folder: all its episodes go into Recent (first one on
      # top) and the first one not watched to the end loads
      eps = sorted((p for p in src.rglob('*') if p.suffix.lower() in VIDEO_EXTS
                    and not p.name.startswith('.') and 'sample' not in p.name.lower()),
                   key=lambda p: str(p).lower())
      if not eps:
        return {'error': f'No videos in {src.name}'}
      positions = self.cfg.get('positions', {})

      def watched(p):
        at, dur = positions.get(str(p), [0, 0])
        return dur and at >= dur * 0.95
      src = next((p for p in eps if not watched(p)), eps[0])
    self.file = src
    self._make_thumb(src)
    if add_history:
      hist = self.cfg.setdefault('history', [])
      for p in reversed(eps):
        if str(p) in hist:
          hist.remove(str(p))
        hist.insert(0, str(p))
      del hist[max(20, len(eps)):]
      save_config(self.cfg)
    pos, dur = self.cfg.get('positions', {}).get(str(src), [0, 0])
    return {'path': str(src), 'name': src.name,
            'total': core.duration_of(src),
            'tracks': core.list_sub_tracks(src),
            'track': self.cfg.get('subtracks', {}).get(str(src), 0),
            'resume': pos if dur else 0,
            'thumb': thumb_uri(src)}

  def _make_thumb(self, src):
    t = thumb_path(src)
    if t.exists():
      return
    THUMBS.mkdir(exist_ok=True)
    dur = core.duration_of(src) or 60
    subprocess.run([core.ffmpeg_path(), '-y', '-loglevel', 'error',
                    '-ss', str(dur * 0.25), '-i', str(src), '-frames:v', '1',
                    '-vf', 'scale=240:-2', '-q:v', '5', str(t)],
                   capture_output=True)

  def recent(self):
    out = []
    positions = self.cfg.get('positions', {})
    for p in self.cfg.get('history', []):
      if not Path(p).exists():
        continue
      pos, dur = positions.get(p, [0, 0])
      out.append({'path': p, 'name': Path(p).name, 'pos': pos, 'dur': dur,
                  'thumb': thumb_uri(p)})
    return out

  def remove_recent(self, path):
    hist = self.cfg.get('history', [])
    if path in hist:
      hist.remove(path)
    self.cfg.get('positions', {}).pop(path, None)
    save_config(self.cfg)
    return self.recent()

  # ---------- playback ----------

  def set_password(self, pw):
    core.airplay_request.password = pw

  def play(self, opts):
    if not self.file:
      return {'error': 'prepare', 'detail': 'No file loaded.'}
    if not self.device:
      return {'error': 'prepare', 'detail': 'No AirPlay device. Is the receiver app running?'}
    name, ip, port = self.device
    src = self.file
    self.opts = dict(opts)
    resume = float(opts.get('resume') or 0)
    track = int(opts.get('track') or 0)
    self.offset = 0.0
    try:
      if self.playing:
        # stop the receiver before its stream goes away, like Apple's senders:
        # deleting the stream under a playing AirPin wedged it (16 Dec)
        try:
          core.airplay_request(ip, port, 'POST', '/stop', timeout=2)
        except OSError:
          pass
      self._kill_transcoder()
      self.total = core.duration_of(src)
      self.cfg['smooth'] = bool(opts.get('smooth'))
      if opts.get('subs') or opts.get('smooth'):
        # Airflow-style: transcode while streaming, starts in seconds
        hls, self.transcoder = core.live_stream(
          src, int(resume), track, subs=bool(opts.get('subs')),
          smooth=self.cfg['smooth'])
        if opts.get('subs'):
          self.cfg.setdefault('subtracks', {})[str(src)] = track
        self.offset = float(int(resume))
        core.OneFileHandler.file_path = hls
        # a new URL per stream: AirPin ignores a /play for the URL it already
        # shows, so another video from 0:00 would never start
        url_name, frac = f'index.m3u8?s={hls.name}', 0.0
      else:
        played = core.remux(src) if opts.get('fix_audio') else src
        core.OneFileHandler.file_path = played
        url_name = urllib.parse.quote(played.name)
        frac = resume / self.total if resume and self.total else 0.0
      if not self.server:
        self.server = core.start_server(core.OneFileHandler.file_path)
      url = (f'http://{core.my_lan_ip(ip)}:{self.server.server_address[1]}/'
             f'{url_name}')
      core.play(ip, port, url, frac)
    except core.PlayError as e:
      if e.status == 401:
        rejected = bool(core.airplay_request.password)
        core.airplay_request.password = None
        return {'need_password': True, 'rejected': rejected}
      return {'error': 'play', 'detail': str(e)}
    except SystemExit as e:
      return {'error': 'prepare', 'detail': str(e) or 'Failed.'}
    except subprocess.CalledProcessError:
      return {'error': 'prepare', 'detail': 'ffmpeg failed. Try without subtitles or audio fix.'}
    except Exception as e:  # never fail silently: the page would wait forever
      return {'error': 'prepare', 'detail': f'{type(e).__name__}: {e}'}
    self.playing, self.paused = True, False
    self.cfg['device'] = name
    self.cfg['password'] = core.airplay_request.password
    self.cfg['last_file'] = str(src)
    save_config(self.cfg)
    return {'ok': True}

  def pause_toggle(self):
    if self.device and self.playing:
      self.paused = not self.paused
      _, ip, port = self.device
      try:
        core.airplay_request(ip, port, 'POST', f'/rate?value={0 if self.paused else 1}.000000')
      except OSError:
        pass
    return {'paused': self.paused}

  def stop(self):
    self.playing, self.paused = False, False
    self._kill_transcoder()
    save_config(self.cfg)
    if self.device:
      _, ip, port = self.device
      try:
        # short timeout: /stop is best-effort, never worth stalling on
        core.airplay_request(ip, port, 'POST', '/stop', timeout=2)
      except OSError:
        pass

  def _seek_to(self, pos):
    # pos = seconds on the file's own timeline. Direct play: the receiver seeks.
    # Live (Smooth / Subtitles): only what the Mac has converted exists, so a jump
    # outside it starts the conversion again from there (~2 s), like Resume does.
    _, ip, port = self.device
    rel = pos - self.offset
    if self.transcoder and not 0 <= rel < core.hls_seconds(core.OneFileHandler.file_path) - 8:
      return self.play(dict(self.opts, resume=pos))
    try:
      core.airplay_request(ip, port, 'POST', f'/scrub?position={max(rel, 0):.3f}')
    except OSError:
      pass

  def skip(self, delta):
    if not (self.device and self.playing):
      return
    _, ip, port = self.device
    try:
      status, data, _ = core.airplay_request(ip, port, 'GET', '/scrub')
    except OSError:
      return
    import re
    d = dict(re.findall(r'(\w+): ([\d.]+)', data)) if status == 200 else {}
    return self._seek_to(max(self.offset + float(d.get('position', 0)) + delta, 0))

  def seek_frac(self, frac):
    # fraction of the full timeline, from a click on the bar
    if not (self.device and self.playing and self.total):
      return
    return self._seek_to(self.total * float(frac))

  def status(self):
    st = {'playing': self.playing, 'paused': self.paused,
          'pos': 0, 'dur': 0, 'total': self.total, 'offset': self.offset}
    if not (self.playing and self.device):
      return st
    _, ip, port = self.device
    try:
      status, data, _ = core.airplay_request(ip, port, 'GET', '/scrub')
    except OSError:
      return st
    if status == 200:
      import re
      d = dict(re.findall(r'(\w+): ([\d.]+)', data))
      st['pos'] = float(d.get('position', 0))
      st['dur'] = float(d.get('duration', 0))
      if st['dur'] > 0 and self.file:
        total = self.total or (st['dur'] + self.offset)
        self.cfg.setdefault('positions', {})[str(self.file)] = [st['pos'] + self.offset, total]
        self._save_tick += 1
        if self._save_tick % 5 == 0:
          save_config(self.cfg)
    return st

  def _kill_transcoder(self):
    if self.transcoder:
      self.transcoder.kill()
      self.transcoder.wait(timeout=5)  # gone before a new stream starts
      self.transcoder = None


def main():
  # conversions left by an app that was force-quit: they only burn CPU now
  subprocess.run(['pkill', '-f', 'ffmpeg .*airplay-hls'], capture_output=True)
  api = Api()
  # Cmd+Q and the Dock's Quit skip win_close: the conversion must still stop
  atexit.register(api._kill_transcoder)
  window = webview.create_window(
    'AirPlay Drop', str(BASE / 'ui.html'),
    js_api=api, width=1020, height=660, min_size=(860, 560),
    frameless=True, easy_drag=False, background_color='#131315')
  api.window = window

  def ready():
    # pywebview 6 hands a dropped file's full path only to a drop handler set
    # from Python (the page's own listener never sees it), so the drop zone's
    # drop is handled here and the result pushed to the page
    from webview.dom import DOMEventHandler

    def on_drop(e):
      files = e.get('dataTransfer', {}).get('files', [])
      path = next((f['pywebviewFullPath'] for f in files if f.get('pywebviewFullPath')), None)
      info = api.set_file(path) if path else {'error': 'Could not read the dropped file. Use Select Video instead.'}
      window.evaluate_js(f'applyFile({json.dumps(info)})')
    window.dom.get_element('#dropzone').events.drop += DOMEventHandler(on_drop, True, True)
    if len(sys.argv) > 1:
      # file passed by the .app droplet: preload it once the UI is up
      api.set_file(sys.argv[1])
  webview.start(ready)


if __name__ == '__main__':
  main()
