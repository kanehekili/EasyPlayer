#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# copyright (c) 2026 kanehekili (kanehekili.media@gmail.com)
# This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License,
# as published by the Free Software Foundation, either version 2 of the License, or (at your option) any
# later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
# warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the  GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along with
# this program; if not, see <https://www.gnu.org/licenses/>.

'''
Created on Dec 4, 2025

@author: matze
based on:
https://github.com/mpv-player/mpv-examples/blob/master/libmpv/qt_opengl/mpvwidget.cpp
https://gitlab.com/robozman/python-mpv-qml-example/-/blob/master/main.py?ref_type=heads

'''

from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QOpenGLContext, QCloseEvent
from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import QByteArray, pyqtSignal, pyqtSlot, QThread
from PyQt6.QtOpenGLWidgets import QOpenGLWidget
try:
    from PyQt6.QtOpenGL import QOpenGLFramebufferObject
except ImportError:
    QOpenGLFramebufferObject = None  #no offscreen render - the displayed frame remains
from lib.mpv import MPV, MpvGlGetProcAddressFn, MpvRenderContext
from FFMPEGTools import  FFStreamProbe, OSTools, ConfigAccessor, GPUTools
import sys, json, FFMPEGTools, getopt, traceback, locale, re, math
from datetime import datetime
from enum import Enum
from threading import Condition
from QtTools import SliderThread, installSigIntHandler
from Slideshow import ImageOverlay, SlideshowController, PICTURE_EXTENSIONS
from AudioPlay import SpectrumController, SpectrumOverlay, HAS_SPECTRUM
import Playlist
from Playlist import PlaylistPanel, PlaylistManager, PLAYLIST_EXTENSIONS, MEDIA_EXTENSIONS
import Osd
from Osd import OsdController
global Log
global AppName

#####################################################
Version = "@xxx@"
#####################################################

AppName="EasyPlayer"
Log = FFMPEGTools.Log
WORK_DIR = OSTools().getWorkingDirectory()
AUDIO_FALLBACK_IMAGE = OSTools().joinPathes(WORK_DIR, "icons", "CosmicRock.jpg")
SLIDE_DURATION = 10
ZOOM_MAX = 8.0  # 800%
ZOOM_STEP = 1.1  # per wheel notch


class MediaKind(Enum):
    """What the current item is. STILL comes from the extension alone, so it is
    never stale - pictures are not probed, which is what made isAudioOnly lie.
    A non-picture counts as VIDEO until the probe says otherwise: the audio-only
    behaviours all gate on AUDIO, so that default fails safe."""
    NONE = 0
    STILL = 1
    AUDIO = 2
    VIDEO = 3

    @classmethod
    def of(cls, path):
        """kind of a path, without probing - for items not loaded yet"""
        if not path:
            return cls.NONE
        if OSTools().getExtension(path).lower() in PICTURE_EXTENSIONS:
            return cls.STILL
        return cls.VIDEO


def get_process_address(_, name):
    glctx = QOpenGLContext.currentContext()
    address = int(glctx.getProcAddress(QByteArray(name)))
    # return ctypes.cast(address, ctypes.c_void_p).value
    return address

class Player(QOpenGLWidget):
    ERR_IDS = ["No video or audio streams selected.", "Failed to recognize file format."]
    triggerUpdate = pyqtSignal(float)
    triggerInitialized = pyqtSignal()
    fileLoaded = pyqtSignal()
    syncPlayStatus = pyqtSignal(int)
    onError = pyqtSignal(str)
    playlistTrackChanged = pyqtSignal(str)
    zoomChanged = pyqtSignal(bool)
    itemEnded = pyqtSignal()  # current track played to its end (mpv thread -> queued)
    mouseActive = pyqtSignal()  # mouse moved over the video surface
    overlayRaised = pyqtSignal()  # z-order of the video overlays changed

    def __init__(self, parent, path=None, isVirtual=False):
        super().__init__(parent)
        self.closePending = False
        self.seekLock = Condition()
        self._scrubbing = False   #slider held down - audio stays off until release
        self.ctx = None
        self._renderNode = None
        self._timePos = 0;
        self._resetItemState()
        self._demuxOffset = 0.1
        self.isIntelGpu = False   # set by _getMPVArgs - must exist before mpv is built
        self._gpuHwdec = "no"     # dito - the decoder video items run on
        self.mpv = self._createMpv(isVirtual)
        self._defaultHwdecCodecs = self.mpv.hwdec_codecs  #restored for every non-VC1 stream
        self.filePath = path
        self.isPlaylist = False
        self._hookEvents()
        self._proc_addr_wrapper = MpvGlGetProcAddressFn(get_process_address)
        self.triggerUpdate.connect(self.do_update)  # works only if video
        self.zoomChanged.connect(self._onZoomChanged)  # queued if mpv/worker thread
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.PartialUpdate)
        self.duration = 0
        self.sliderThread = None
        self.durString = "00:00:00"
        self._opengl_fbo = None
        self.spectrumCtrl = SpectrumController(self)
        self.zoomCtrl = ZoomController(self)
        self._dragPos = None
        self._imageOverlay = ImageOverlay(self)
        self._imageOverlay.hide()
        self.playlistManager = PlaylistManager()
        self.setMouseTracking(True)  # moves without a pressed button - the OSD needs them

    def initializeGL(self) -> None:
        """The render API has no VA display of its own - vaapi's drm route takes
        the render node fd, which works on X11 and Wayland alike."""
        kwArgs = {'opengl_init_params': {'get_proc_address': self._proc_addr_wrapper}}
        node = GPUTools.renderNode() if self._gpuHwdec.startswith('vaapi') else None
        if node:
            try:
                self._renderNode = open(node, 'rb+', buffering=0)  # fd outlives the render context
                kwArgs['drm_display_v2'] = {'crtc_id':-1, 'connector_id':-1,
                    'atomic_request_ptr':None, 'render_fd':self._renderNode.fileno()}
            except OSError:
                Log.info("render node %s not readable - vaapi-copy instead", node)
                self._gpuHwdec = "vaapi-copy,no"
                self.mpv.hwdec = self._gpuHwdec
        self.ctx = MpvRenderContext(self.mpv, 'opengl', **kwArgs)
        if self.ctx:
            self.ctx.update_cb = self._on_update
            self.triggerInitialized.emit()

    def _createMpv(self, isVirtual):
        """Survive a machine whose GL stack cannot serve us. vo has to stay
        libmpv - MpvRenderContext only receives frames from that VO, and any
        other one would open a window of its own - so the fallback is the GL
        mode, not a vo chain like the wid-based players can use."""
        try:
            return MPV(**self._getMPVArgs(isVirtual))
        except Exception:
            if isVirtual:
                raise
            Log.exception("mpv init failed - retrying in software rendering mode")
            return MPV(**self._getMPVArgs(True))

    def _resetItemState(self):
        """everything that describes the current item - one place, so the three
        callers cannot drift apart. Runs before mpv is built, which is why the
        log handler can rely on lastError existing."""
        self.streamData = None
        self.isAudioOnly = False
        self.kind = MediaKind.NONE
        self.lastError = None
        self._probedPath = None

    def setStreamData(self, fn):
        self.filePath = None
        self.isPlaylist = False
        self._resetItemState()
        if fn:
            ext = FFMPEGTools.OSTools().getExtension(fn)
            self.isPlaylist = ext.lower() in PLAYLIST_EXTENSIONS
            self.filePath = fn
            return True

    def _tweak(self, streamData):
        #only write hwdec-codecs when it changes - the write reinitialises the decoder
        want = "vc1" if streamData.isVC1Codec() else self._defaultHwdecCodecs
        if self.mpv.hwdec_codecs != want:
            self.mpv.hwdec_codecs = want
            Log.info("Optimized for VC1" if want == "vc1" else "hwdec codecs restored")
        interlaced = streamData.interlaced
        isTransportStream = streamData.isTransportStream() or interlaced
        #mpv reads this option only at construction, so the running instance needs it set directly too
        self._demuxOffset = 1.5 if isTransportStream else 0.1 #1.5 solves mpegts seek
        self.mpv.hr_seek_demuxer_offset = self._demuxOffset
        self.mpv.deinterlace = "yes" if interlaced else "no"
        if isTransportStream:
            Log.info("Transport stream. Setting seek offset to high and interlacing: %d"%(interlaced))
           
            

    def asyncSeek(self, seconds):
        self._muteWhileSeeking(True)
        if not self.sliderThread:
            self.sliderThread = SliderThread(self.seek) 
        self.sliderThread.seekTo(seconds)

    def seek(self, seconds):
        self._seekAndWait(seconds, "absolute")

    def seekRelative(self, seconds):
        self._seekAndWait(seconds, "relative")

    #armed before the seek so a fast seek can't be missed - same primitive as VideoCut's _seekAndWait
    def _seekAndWait(self, seconds, mode):
        try:
            with self.mpv.prepare_and_wait_for_event("playback-restart", timeout=3):
                self.mpv.seek(seconds, mode)
        except Exception:
            Log.info("Seek did not complete: %s %s", seconds, mode)
        if not self._scrubbing:
            self._muteWhileSeeking(False)

    #stays muted while held, so per-seek unmuting can't let audio through between seeks
    def muteForScrub(self, scrubbing):
        self._scrubbing = scrubbing
        self._muteWhileSeeking(scrubbing)

    def _hookEvents(self):
        self.mpv.observe_property("eof-reached", self._onPlayEnd)
        self.mpv.observe_property("time-pos", self._onTimePos)  # messes up timing!
        self.mpv.observe_property("media-title", self._onMediaTitle)
        self.mpv.observe_property("duration", self._onDuration)
        self.mpv.observe_property("hwdec-current", self._onHwdecChanged)

    def _onHwdecChanged(self, _name, value):
        """the decoder actually in use - mpv falls back on its own, silently"""
        if value:  # None on load and teardown, twice per file
            Log.info("Decoder: %s", "software" if value == 'no' else value)

    def resizeGL(self, w, h):
        self._opengl_fbo = True
        self.spectrumCtrl.setGeometry(0, 0, w, h)
        self._imageOverlay.setGeometry(0, 0, w, h)

    def wheelEvent(self, event):
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier and self.zoomCtrl.isZoomable():
            delta = event.angleDelta().y()
            if delta:
                pos = event.position()
                self.zoomCtrl.zoomAt(delta / 120.0, pos.x(), pos.y())
                event.accept()
                return
        super().wheelEvent(event)

    @pyqtSlot(bool)
    def _onZoomChanged(self, isActive):
        if self._dragPos is not None:
            return  # keep the closed hand until the drag ends
        if isActive:
            self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        else:
            self.unsetCursor()

    def restoreCursor(self):
        """the cursor the current state asks for - zoom hand or plain arrow"""
        self._onZoomChanged(self.zoomCtrl.isActive())

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.zoomCtrl.isActive():
            self._dragPos = event.position()
            self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self.mouseActive.emit()
        if self._dragPos is not None:
            pos = event.position()
            self.zoomCtrl.panBy(pos.x() - self._dragPos.x(), pos.y() - self._dragPos.y())
            self._dragPos = pos
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragPos is not None and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._dragPos = None
            self._onZoomChanged(self.zoomCtrl.isActive())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintGL(self):
        if self.ctx and self._opengl_fbo:
            sc = self.devicePixelRatio()
            fbo = {'w': int(self.width() * sc), 'h': int(self.height() * sc),
                   'fbo': self.defaultFramebufferObject()}
            self.ctx.render(flip_y=True, opengl_fbo=fbo)

    def paintEvent(self, event):
        super().paintEvent(event)

    def showImage(self, path):
        self.zoomCtrl.resetState()
        self._imageOverlay.setImage(path)
        self._imageOverlay.show()
        self._imageOverlay.raise_()
        self.overlayRaised.emit()

    def hideImage(self):
        self.zoomCtrl.resetState()
        self._imageOverlay.clearImage()
        self._imageOverlay.hide()

    def do_update(self):
        self.update()

    @pyqtSlot()
    def _on_update(self):
        if not self.closePending:
            self.triggerUpdate.emit(self._timePos)

    def _onPlayEnd(self, _name, val):
        if self.closePending or val != True:
            return
        path = self.mpv.path
        if path and OSTools().getExtension(path).lower() in PICTURE_EXTENSIONS:
            return  # stills are timed by the slideshow, not by mpv
        self.itemEnded.emit()

    def hasNextTrack(self):
        try:
            pos = self.mpv.playlist_pos
            return pos is not None and pos < len(self.mpv.playlist) - 1
        except Exception:
            return False

    def _onMediaTitle(self, _name, val):
        if self.closePending:
            return
        if val and self.isPlaylist:
            self.playlistTrackChanged.emit(val)

    def _prepareTrack(self, idx):
        """kind + decoder for the item about to load, addressed by playlist index"""
        if self.mpv is None:
            return
        try:
            entries = self.mpv.playlist
            if 0 <= idx < len(entries):
                self._prepareTrackPath(entries[idx].get('filename') or '')
        except Exception:
            Log.info("track preparation failed")

    def _prepareTrackPath(self, path):
        """The kind comes from the extension - no probe, so it cannot go stale
        the way isAudioOnly does for pictures. _probeCurrentTrack later refines
        VIDEO to AUDIO.

        Intel only: vaapi-copy is the one hw path that engages inside the GL
        FBO, but it costs over a second on a single large still - the overlay
        cannot paint until mpv is done with the same file. Stills decode in
        software (identical pixels, ~10x faster), video keeps the hw path."""
        if self.mpv is None or not path:
            return
        self.kind = MediaKind.of(path)
        if self.kind is MediaKind.VIDEO and path == self._probedPath:
            # already probed - isAudioOnly still describes this very path, and no
            # second probe will run to refine the conservative VIDEO default
            self.kind = MediaKind.AUDIO if self.isAudioOnly else MediaKind.VIDEO
        if not self.isIntelGpu:
            return
        want = 'no' if self.kind is MediaKind.STILL else self._gpuHwdec
        try:
            # mpv reports hwdec as a list - join it back, or the write happens on
            # every navigation and re-inits the decoder for nothing
            current = self.mpv.hwdec
            if isinstance(current, (list, tuple)):
                current = ",".join(current)
            if current != want:
                self.mpv.hwdec = want
        except Exception:
            Log.info("hwdec selection failed")

    def nextTrack(self):
        """Manual navigation wraps around. A running show never calls this at
        the last item (onItemEnded checks hasNextTrack), so shows still end."""
        try:
            count = len(self.mpv.playlist)
            pos = self.mpv.playlist_pos
            if count > 1 and pos == count - 1:
                self._prepareTrack(0)
                self.mpv.playlist_pos = 0          # wrap to the first item
            else:
                self._prepareTrack(pos + 1)
                self.mpv.playlist_next()
        except Exception:
            Log.info("no nextTrack")

    def prevTrack(self):
        try:
            count = len(self.mpv.playlist)
            pos = self.mpv.playlist_pos
            if count > 1 and pos == 0:
                self._prepareTrack(count - 1)     # wrap to the last item
                self.mpv.playlist_pos = count - 1
            else:
                self._prepareTrack(pos - 1)
                self.mpv.playlist_prev()
        except Exception:
            Log.info("no prevTrack")

    def jumpToTrack(self, idx):
        """Jump to a specific playlist index. Transport is applied by PlaybackController."""
        try:
            self._prepareTrack(idx)
            self.mpv.playlist_pos = idx
        except Exception:
            Log.info("jumpToTrack %d failed", idx)

    def startPlayingList(self, paths, startIdx=0):
        """Load an in-memory path list into mpv and start at startIdx. Runs in Worker."""
        self.isPlaylist = True
        self.filePath = None
        self._resetItemState()
        if not paths:
            self.fileLoaded.emit()
            return
        self.mpv.stop()
        self.mpv.playlist_clear()
        startIdx = max(0, min(startIdx, len(paths) - 1))
        # playlist-start keeps mpv from auto-starting entry 0 while we append;
        # playlist-play-index then starts exactly the file that was opened
        self.mpv['playlist-start'] = startIdx
        self._prepareTrackPath(paths[startIdx])
        for p in paths:
            self.mpv.loadfile(p, 'append')
        self.mpv.command('playlist-play-index', startIdx)
        self._getReady()
        if self.lastError:
            self.fileLoaded.emit()
            return
        self._probeCurrentTrack()

    def _probeCurrentTrack(self):
        if self.closePending or not self.mpv:
            return
        path = self.mpv.path
        if not path:
            self.fileLoaded.emit()
            return
        if path == self._probedPath:
            return
        self._probedPath = path
        self.zoomCtrl.reset()
        self.streamData = None
        try:
            sd = FFStreamProbe(path)
            self.streamData = sd
            self.isAudioOnly = sd.getVideoStream() is None
            if self.kind is not MediaKind.STILL:  # a picture stays a picture
                self.kind = MediaKind.AUDIO if self.isAudioOnly else MediaKind.VIDEO
            self._tweak(sd)
        except IOError:
            Log.exception("Setting Stream Data")
            self.lastError = "Invalid media file"
            self.onError.emit(self.lastError)
        self.fileLoaded.emit()


    def _onTimePos(self, _name, val):
        if self.closePending:
            return
        if val is not None:
            self._timePos = val
            if self.isAudioOnly:
                self._on_update()
            
    def startPlaying(self):
        if self.filePath is not None:
            if self.isPlaylist:
                entries = self.playlistManager.parse(self.filePath)
                if not entries:
                    self.lastError = "Empty or unreadable playlist"
                    self.onError.emit(self.lastError)
                else:
                    self._prepareTrackPath(entries[0])
                    self.mpv.loadfile(entries[0], 'replace')
                    for entry in entries[1:]:
                        self.mpv.loadfile(entry, 'append')
            else:
                self._prepareTrackPath(self.filePath)
                self.mpv.loadfile(self.filePath)
            self._getReady()
            if not self.lastError:
                self._probeCurrentTrack()
                return
        self.fileLoaded.emit()
    
    def _getReady(self):
        self.seekLock = Condition()
        self.lastError = None
        self.mpv.observe_property("duration", self._onReadyWait)
        with self.seekLock:
            res = self.seekLock.wait(timeout=5.0)  # networking=15
            # broken = len(self.lastError)>0
            # print("ready: %d, broken:%s"%(res,self.lastError))
            # self.isReadable=res and not broken
            self.isReadable = res     
    
    def _onDuration(self, __name, val):
        if val is not None:
            self.duration = val
            Log.info("durance detected:%.3f" % (val))  
            self.durString = '{:02.0f}:{:02.0f}:{:02.0f}'.format(val // 3600, val % 3600 // 60, val % 60)
            self._on_update()
    
    def _onReadyWait(self, name, val):
        if val is not None:
            with self.seekLock:
                    self.mpv.unobserve_property(name, self._onReadyWait)
                    self._onDuration(name, val)
                    self.seekLock.notify()
    
    def isPlaying(self):
        return not self.mpv.pause

    def hasVideoTrack(self):
        """mpv.vid reads 'auto' until a track is resolved - truthiness is not
        enough, or the audio cover is suppressed right after a track change"""
        vid = self.mpv.vid
        if vid in (False, None, 'no'):
            return False
        if vid == 'auto':  # unresolved - ask what is actually decoding
            return bool(self.mpv.video_params)
        return True

    def isEOF(self):
        return self.mpv.eof_reached

    def setPaused(self, paused):
        if self.mpv is not None:
            self.mpv.pause = paused

    def setAudio(self, idx):
        if idx == 0:
            self.mpv["mute"] = "yes"
            self.mpv.audio = "no"
        else:
            self.mpv["mute"] = "no"
            self.mpv.audio = idx

    def _muteWhileSeeking(self, isSeeking):
        #the scrub release runs on a timer - the file may be gone by then
        if self.mpv is None or self.mpv.audio == 0:
            return
        if isSeeking:
            self.mpv["mute"] = "yes"
        else:
            self.mpv["mute"] = "no"

    def setSubtitles(self, idx):
        self.mpv.sid = int(idx)

    def getSourceDir(self):
        if self.filePath:
            return OSTools().getDirectory(self.filePath)
        return OSTools().getHomeDirectory()

    #display size of the decoded frame, (0,0) until the first one arrives
    def videoSize(self):
        params = self.mpv.video_out_params or {}
        return params.get("dw") or 0, params.get("dh") or 0

    #runs func with the subtitles out of the picture
    def _withoutOverlays(self, func):
        subtitles = self.mpv.sub_visibility
        self.mpv.sub_visibility = False
        try:
            return func()
        finally:
            self.mpv.sub_visibility = subtitles

    #the current frame as a QImage, rendered offscreen at the given size
    def _grabFrame(self, width, height):
        if self.ctx is None or QOpenGLFramebufferObject is None or width < 1 or height < 1:
            return None
        return self._withoutOverlays(lambda: self._renderToFbo(width, height))

    def _renderToFbo(self, width, height):
        self.makeCurrent()
        fbo = QOpenGLFramebufferObject(QtCore.QSize(width, height))
        try:
            self.ctx.render(flip_y=True,
                            opengl_fbo={'w': width, 'h': height, 'fbo': fbo.handle()})
            return fbo.toImage()
        finally:
            del fbo
            self.doneCurrent()

    #what the widget shows right now, at widget size - needs no FBO of our own
    def _grabDisplayedFrame(self):
        if self.ctx is None:
            return None
        return self._withoutOverlays(self.grabFramebuffer)

    #a single color all over means the source rendered nothing we can use
    def _isFlatImage(self, image):
        stepX = max(1, image.width() // 8)
        stepY = max(1, image.height() // 8)
        colors = {image.pixel(x, y)
                  for x in range(0, image.width(), stepX)
                  for y in range(0, image.height(), stepY)}
        return len(colors) < 2

    #mpv's own screenshot command cannot read a vaapi surface - the GL widget always can
    def screenshotImage(self):
        flat = None
        for source in (lambda: self._grabFrame(*self.videoSize()), self._grabDisplayedFrame):
            try:
                image = source()
            except Exception:
                Log.info("screenshot source failed - taking the next one")
                continue
            if image is None or image.isNull():
                continue
            if not self._isFlatImage(image):
                return image
            if flat is None:
                flat = image  #a black frame is a frame - keep it, but keep looking
        return flat

    #stills and video land next to their file - a stream has none, so it goes home
    def _shotBasePath(self):
        path = self.mpv.path or self.filePath
        if not path or '://' in path:
            return OSTools().joinPathes(OSTools().getHomeDirectory(), AppName)
        return OSTools().getPathWithoutExtension(path)

    #the frame's own time, so two shots of one film are two files
    def _frameStamp(self):
        pos = int(self._timePos or 0)
        return '%02d-%02d-%02d' % (pos // 3600, pos % 3600 // 60, pos % 60)

    def takeScreenShot(self):
        """mpv renders the video, ImageOverlay renders the stills - each one is
        grabbed where it is drawn, and named after what identifies it"""
        if self.kind is MediaKind.STILL:
            image = self._imageOverlay.visibleImage()
            stamp = datetime.now().strftime("%y%m%d-%H%M%S")
        else:
            image = self.screenshotImage()
            stamp = self._frameStamp()
        if image is None or image.isNull():
            Log.info("no screenshot source delivered a picture")
            return None
        path = self._shotBasePath() + "_" + stamp + '.jpg'
        return path if image.save(path) else None

    def closeEvent(self, event: QCloseEvent) -> None:
        """free mpv_context and terminate player before closing the widget"""
        self.spectrumCtrl.stopCapture()
        self.ctx.free()
        if self._renderNode:
            self._renderNode.close()
        if self.sliderThread:
            self.sliderThread.stop()
        self.mpv.terminate()
        self.mpv = None
        event.accept()

    # test code - not wired up, kept as a reference argument set
    def _getMPVArgsEasy(self,isVirtual):
        kwArgs = {"hwdec":"no", "log_handler":self._passLog, "loglevel": 'error', "pause":False, "audio": "1", "keep_open": "always", "vo":"libmpv",
                "input_vo_keyboard": False, "video-latency-hacks": "yes", "hr_seek": 'yes', "hr_seek_demuxer_offset": self._demuxOffset,  # below is test
                "demuxer_max_back_bytes":'150M', "demuxer_max_bytes":'150M', "demuxer_cache_wait":'no', "stream_buffer_size":'255MiB',
                "audio-display":"embedded-first"
                }
        if isVirtual:
            kwArgs['gpu-dumb-mode'] = 'yes'
            kwArgs['vd-lavc-dr'] = 'no'
        return kwArgs
    
    def _getMPVArgs(self,isVirtual):
        kwArgs= {"hwdec":"no", #GPUTools decides - never "auto-safe", that probes nvdec
            "vo":"libmpv", #depends on backend - see below
            "log_handler":self._passLog,
            "loglevel" : 'error',
            "input_vo_keyboard" : False,  #We'll take the qt events
            "video_sync" : "desync", #improves seeking instead of audio = off
            "keep_open" : "always",
            "demuxer_lavf_analyzeduration" : 100.0,
            "video-latency-hacks" : "yes", #efficent for fast seek
            "hr_seek" : 'yes',            #yes for slider search
            "hr_seek_demuxer_offset" : self._demuxOffset, #offset too large (2.1) will slow everything down, only if hr_seek is true
            "cache" : 'yes',
            "demuxer_seekable_cache" : 'yes',
            "volume" : 100,
            "audio-display":"embedded-first",
            "opengl_early_flush":'yes',
            "image_display_duration": "inf"
            }
        if isVirtual:  # software rendering - no GPU specifics at all
            Log.info("Runs in VIRTGL mode")
            #also resets it on the software retry - nothing to switch per item there
            self.isIntelGpu = False
        else:
            # vaapi-copy is the only hw path that engages inside the GL FBO and
            # it stalls on a single large still - _prepareTrackPath picks per item
            self.isIntelGpu = GPUTools.is_intel_gpu_active()
        #resolved before mpv is built, so the very first file already gets the right
        #decoder - setting it after the GL context exists leaves that file on the default
        gpuArgs = GPUTools.gpuArgs(isVirtual, nvdecCopy=False)
        self._gpuHwdec = gpuArgs["hwdec"]  #what video items run on - stills switch away
        kwArgs.update(gpuArgs)
        return kwArgs
        
    def _passLog(self, __loglevel, component, message):
        msg = '{}: {}'.format(component, message)
        with self.seekLock:
            if message.strip() in self.ERR_IDS:
                Log.error(">%s", msg)
                self.lastError = message
                self.onError.emit(message)
                self.seekLock.notify_all()


class ZoomController:
    """Pointer-centred zoom for video (mpv video-zoom/video-pan) and for stills
    (ImageOverlay transform). Never below 100%."""

    def __init__(self, player):
        self.player = player
        self.factor = 1.0
        self.panX = 0.0
        self.panY = 0.0

    def resetState(self):
        self.factor = 1.0
        self.panX = 0.0
        self.panY = 0.0
        self.player.zoomChanged.emit(False)

    def reset(self):
        """called off the GUI thread - touch mpv only, the overlay resets itself"""
        self.resetState()
        self.player.mpv.video_zoom = 0.0
        self.player.mpv.video_pan_x = 0.0
        self.player.mpv.video_pan_y = 0.0

    def isActive(self):
        return self.factor > 1.0

    def isZoomable(self):
        srcW, __srcH = self._sourceSize()
        return bool(srcW)

    def zoomAt(self, steps, mx, my):
        """steps: wheel notches (>0 = zoom in), mx/my: cursor in widget coords"""
        target = max(1.0, min(ZOOM_MAX, self.factor * (ZOOM_STEP ** steps)))
        if target == self.factor:
            return
        srcW, srcH = self._sourceSize()
        if not srcW or not srcH:
            return
        w, h = self.player.width(), self.player.height()
        fit = min(w / srcW, h / srcH)
        self.panX = self._pan(mx, w, srcW * fit * self.factor, srcW * fit * target, self.panX)
        self.panY = self._pan(my, h, srcH * fit * self.factor, srcH * fit * target, self.panY)
        self.factor = target
        self._apply()

    def panBy(self, dx, dy):
        """shift the visible section by a mouse delta in widget coords"""
        srcW, srcH = self._sourceSize()
        if not srcW or not srcH:
            return
        w, h = self.player.width(), self.player.height()
        fit = min(w / srcW, h / srcH)
        sizeX, sizeY = srcW * fit * self.factor, srcH * fit * self.factor
        self.panX = self._clampPan(self.panX + dx / sizeX, w, sizeX)
        self.panY = self._clampPan(self.panY + dy / sizeY, h, sizeY)
        self._apply()

    def _pan(self, pos, winSize, oldSize, newSize, pan):
        start = (winSize - oldSize) / 2 + pan * oldSize
        rel = (pos - start) / oldSize  # cursor position inside the source, 0..1
        newPan = (pos - rel * newSize - (winSize - newSize) / 2) / newSize
        return self._clampPan(newPan, winSize, newSize)

    def _clampPan(self, pan, winSize, size):
        limit = max(0.0, (size - winSize) / (2 * size))
        return max(-limit, min(limit, pan))

    def _overlay(self):
        overlay = self.player._imageOverlay
        return overlay if overlay.isVisible() else None

    def _sourceSize(self):
        overlay = self._overlay()
        if overlay:
            return overlay.imageSize()
        try:
            return self.player.mpv.dwidth, self.player.mpv.dheight
        except Exception:
            return None, None

    def _apply(self):
        self.player.zoomChanged.emit(self.isActive())
        overlay = self._overlay()
        if overlay:
            overlay.setTransform(self.factor, self.panX, self.panY)
            return
        self.player.mpv.video_zoom = math.log2(self.factor)
        self.player.mpv.video_pan_x = self.panX
        self.player.mpv.video_pan_y = self.panY
        self.player.update()


class PlaybackController:
    """Single source of truth for "is the player advancing?".

    playing : transport - the slide timer runs / mpv is unpaused. This is what
              the play button shows and toggles.
    follow  : when the current item ends, move to the next one. Only an explicit
              play press turns it on.

    Everything else derives from these two. This is the only place that emits
    syncPlayStatus.
    """

    def __init__(self, player, slideshowCtrl):
        self._player = player
        self._slideshow = slideshowCtrl
        self._playing = False
        self._follow = False

    def isPlaying(self):
        return self._playing

    def follows(self):
        return self._follow

    def atEnd(self):
        """stopped on the last item - the show button should start over"""
        return not self._playing and not self._player.hasNextTrack()

    def toggle(self):
        """the one entry point for the play/pause button - transport only.
        follow is kept either way, so a paused show resumes as a show."""
        self.setPlaying(not self._playing)

    def setFollow(self, follow):
        """enter or leave show mode without touching the transport"""
        self._follow = follow
        if not follow and self._slideshow.isShowingStill():
            self.setPlaying(False)   # a still cannot play by itself

    def setPlaying(self, playing, follow=None):
        if follow is not None:
            self._follow = follow
        self._playing = playing
        self._apply()
        self._player.syncPlayStatus.emit(self._playing)

    def setInitial(self, playing, follow):
        """intent for a stream about to load - applied once the item is on screen"""
        self._playing = playing
        self._follow = follow

    def onItemLoaded(self):
        """a new item is on screen. A running show keeps running; otherwise the
        item decides: a video plays once, a still holds."""
        if self._player.lastError:
            self.setPlaying(False, follow=False)
            return
        if not (self._playing and self._follow):
            self._follow = False   # a paused show does not sneak on via navigation
            self._playing = not self._slideshow.isShowingStill()
        self._apply()
        self._player.syncPlayStatus.emit(self._playing)

    def onItemEnded(self):
        """current item finished - roll on only if we are following"""
        if self._playing and self._follow and self._player.hasNextTrack():
            self._player.nextTrack()
            return
        self.setPlaying(False, follow=False)

    def _apply(self):
        if self._slideshow.isShowingStill():
            self._player.setPaused(True)  # mpv holds the still, the timer drives it
            self._slideshow.setRunning(self._playing)
        else:
            self._slideshow.setRunning(False)
            self._player.setPaused(not self._playing)


class AudioDisplayController:
    def __init__(self, player, settings, fallbackImage):
        self._player = player
        self._settings = settings
        self._fallbackImage = fallbackImage

    def update(self):
        if not self._player.isAudioOnly:
            self._player.spectrumCtrl.stopCapture()
            return
        if self._settings.hasEQ() and self._player.spectrumCtrl.startCapture():
            self._player.hideImage()
            return
        # no EQ, or capture failed - never leave the player blank
        self._player.spectrumCtrl.stopCapture()
        if not self._player.hasVideoTrack():
            self._player.showImage(self._fallbackImage)

    def suspend(self):
        """paused audio: stop the capture but leave the cover up, not a black player"""
        self._player.spectrumCtrl.stopCapture()
        if self._player.isAudioOnly and not self._player.hasVideoTrack():
            self._player.showImage(self._fallbackImage)


class MainFrame(QtWidgets.QMainWindow):
    SLIDER_RESOLUTION = 1000 * 1000
    
    def __init__(self, qapp, aPath=None, isVirtual=False):
        self._isStarted = False
        self.__qapp = qapp
        super(MainFrame, self).__init__()
        self.isVirtual = isVirtual  # -v or the stored setting - the dialog shows it
        self.player = Player(self, aPath, isVirtual)
        self.settings = SettingsModel(self)
        self.audioMapping = None
        self.playlistThread = None
        self.setWindowIcon(getAppIcon())
        self._fullscreen = False
        self._panelWasVisible = False
        self.playlistPanel = PlaylistPanel(self, aPath)
        self.playlistPanel.hide()
        self._panelDirty = False
        self._sliderSeeking = False
        self._scrubWasPlaying = False
        self.playlistManager = PlaylistManager()
        self.initUI()
        self.slideshowCtrl = SlideshowController(self.player, self)
        self.playback = PlaybackController(self.player, self.slideshowCtrl)
        self.audioDisplayCtrl = AudioDisplayController(self.player, self.settings, AUDIO_FALLBACK_IMAGE)
        self.centerWindow()
        self.show()
        QtCore.QTimer.singleShot(50, self.__queueStarted)
    
    def initUI(self):
        # ##the actions
        
        self.loadAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("loadAction")), self.tr('Load media file (Ctrl+L)'), self)
        self.loadAction.setShortcut('Ctrl+L')
        self.loadAction.triggered.connect(self.loadFile)
        
        self.playAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("playStart")), self.tr('Play media (toggle with space)'), self)
        self.shortcutPlay = QtGui.QShortcut(QtGui.QKeySequence("Space"), self)
        self.shortcutPlay.setContext(QtCore.Qt.ShortcutContext.ApplicationShortcut)
        self.shortcutPlay.activated.connect(self.playVideo)
        self.playAction.triggered.connect(self.playVideo)

        self.showAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("slideshow")), self.tr('Play the list from the selected item'), self)
        self.showAction.setCheckable(True)
        self.showAction.triggered.connect(self.runShow)

        self.stopAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("stopAction")), self.tr('Stop (pause and leave fullscreen)'), self)
        self.stopAction.triggered.connect(self.stopVideo)

        self.prevAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("prev")), self.tr('Previous picture/video (Ctrl+Left)'), self)
        self.prevAction.triggered.connect(self.player.prevTrack)
        self.prevAction.setEnabled(False)

        self.nextAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("next")), self.tr('Next picture/video (Ctrl+Right)'), self)
        self.nextAction.triggered.connect(self.player.nextTrack)
        self.nextAction.setEnabled(False)

        self.infoAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("infoAction")), self.tr('Codec info (Ctrl+I)'), self)
        self.infoAction.setShortcut('Ctrl+I')
        self.infoAction.triggered.connect(self.showCodecInfo)

        self.photoAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("photoAction")), self.tr('Take screenshot (Ctrl+P)'), self)
        self.photoAction.setShortcut('Ctrl+P')
        self.photoAction.triggered.connect(self.takeScreenShot)

        self.rotateAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("rotateAction")), self.tr('Rotate picture (Ctrl+R)'), self)
        self.rotateAction.setShortcut('Ctrl+R')
        self.rotateAction.setEnabled(False)
        self.rotateAction.triggered.connect(self.rotatePicture)

        self.fsAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("fullscreen")), self.tr('Fullscreen (F11 and ESC)'), self)
        self.fsAction.setShortcut('F11')
        self.fsAction.triggered.connect(self._setFullscreen)

        self.mediaSettings = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("mediaSettings")), self.tr('Settings'), self)
        self.mediaSettings.setShortcut('Ctrl+T')
        self.mediaSettings.triggered.connect(self._openMediaSettings)

        self.shortcutPrev = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+Left"), self)
        self.shortcutPrev.setContext(QtCore.Qt.ShortcutContext.ApplicationShortcut)
        self.shortcutPrev.activated.connect(self.player.prevTrack)

        self.shortcutNext = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+Right"), self)
        self.shortcutNext.setContext(QtCore.Qt.ShortcutContext.ApplicationShortcut)
        self.shortcutNext.activated.connect(self.player.nextTrack)

        self.playlistPanelAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("playlistPanel")), self.tr('Playlist panel (Ctrl+Shift+L)'), self)
        self.playlistPanelAction.setCheckable(True)
        self.playlistPanelAction.setShortcut('Ctrl+Shift+L')
        self.playlistPanelAction.toggled.connect(self.playlistPanel.setVisible)

        self.languagebox = QtWidgets.QComboBox()
        #items arrive in _updateLang, after the first show - keep it fitting them
        self.languagebox.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.languagebox.currentTextChanged.connect(self._onLanguageChanged)
        self.languagebox.setToolTip(self.tr("Select audio"))

        '''
        self.eqAction = QtGui.QAction(QtGui.QIcon(ICOMAP.ico("eq")), 'Spectrum analyzer', self)
        self.eqAction.setCheckable(True)
        self.eqAction.setChecked(self.settings.hasEQ())
        self.eqAction.setEnabled(HAS_SPECTRUM)
        self.eqAction.toggled.connect(self.settings.setEQ)
        '''
        
        self.toolbar = self.addToolBar('Main')
        self.toolbar.addAction(self.loadAction)
        self.toolbar.addSeparator()
        self.toolbar.addAction(self.prevAction)
        self.toolbar.addAction(self.playAction)
        self.toolbar.addAction(self.showAction)
        self.toolbar.addAction(self.nextAction)
        self.toolbar.addAction(self.infoAction)
        self.toolbar.addAction(self.photoAction)
        self.toolbar.addAction(self.rotateAction)
        self.toolbar.addSeparator()
        self.toolbar.addAction(self.mediaSettings)
        self.toolbar.addWidget(self.languagebox)
        self.toolbar.addSeparator()
        spacer = QtWidgets.QWidget()
        spacer.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        self.toolbar.addWidget(spacer)
        self.toolbar.addAction(self.playlistPanelAction)
        self.toolbar.addAction(self.fsAction)

        color = self.toolbar.palette().color(QtGui.QPalette.ColorRole.Window)
        bc = color.darker(120)
        darker = color.darker(150)
        lighter = color.lighter(140)
        self.toolbar.setStyleSheet("QToolBar { background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1,stop: 0 %s, stop: 1.0 %s); border: 1px solid %s;}" % (darker.name(), lighter.name(), bc.name()))


        #The info row below:
        self.ui_InfoRow = QtWidgets.QFrame()
        self.ui_InfoRow.setStyleSheet("QFrame { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 %s, stop:1 %s); border: 1px solid %s; }" % (darker.name(), lighter.name(), bc.name()))
        fontM = QtGui.QFontMetrics(self.font())
        self.ui_InfoRow.setFixedHeight(fontM.height() + round(fontM.height() * 0.5))

        rowLayout = QtWidgets.QHBoxLayout(self.ui_InfoRow)
        rowLayout.setContentsMargins(4, 0, 4, 0)
        rowLayout.setSpacing(0)

        self.ui_NowPlaying = QtWidgets.QLabel()
        self.ui_NowPlaying.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        self.ui_NowPlaying.setAlignment(QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft)
        self.ui_NowPlaying.setStyleSheet("QLabel { background: transparent; border: none; }")

        self.ui_InfoLabel = QtWidgets.QLabel(self)
        self.ui_InfoLabel.setStyleSheet("QLabel { background: transparent; border: none; }")
        self.ui_InfoLabel.setText("0")
        self.ui_InfoLabel.setAlignment(QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignRight)
        self.ui_InfoLabel.setToolTip(self.tr("Infos about the media position"))
        rowLayout.addWidget(self.ui_NowPlaying)
        rowLayout.addWidget(self.ui_InfoLabel)

        self._createSlider()
       
        self._mainBox = self._makeLayout()
        wid = QtWidgets.QWidget(self)
        self.setCentralWidget(wid)
        wid.setLayout(self._mainBox)
        self.resize(1024, 640)
        # --- shortcut for fullscreen toggle ---
        # F11 Shortcut is defined in the fullscreen action
        QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Escape), self, activated=self._setNormalScreen)
        self.osdCtrl = OsdController(self.player,
            (self.prevAction, self.playAction, self.stopAction, self.nextAction))
        self.player.mouseActive.connect(self.osdCtrl.wake)
        self.player.overlayRaised.connect(self.osdCtrl.raiseToTop)
        self.player.triggerInitialized.connect(self._showIdleIcon)
        self.player.onError.connect(self._onPlayerError)

    def takeScreenShot(self):
        path = self.player.takeScreenShot()
        if path:
            self.getMessageDialog(self.tr("Screenshot saved at:"), path).show()
        else:
            self.getErrorDialog(self.tr("Screenshot failed"), self.tr("No picture could be taken from this frame"), "").show()

    def rotatePicture(self):
        failed = self.slideshowCtrl.rotate(90)
        if failed:
            self.getErrorDialog(self.tr("Rotation not saved"),
                                self.tr("%s keeps its old orientation") % (failed),
                                self.tr("JPEG and TIFF need exiv2 installed. HEIC and AVIF "
                                        "cannot be written at all - the turn stays on screen.")).show()

    def _openMediaSettings(self):
        dlg = SettingsDialog(self, self.settings)
        dlg.show()

    def _setFullscreen(self):
        if not self._fullscreen:
            self._panelWasVisible = self.playlistPanel.isVisible()
            self.toolbar.hide()
            self.playlistPanel.hide()
            self.osdCtrl.takeWidgets(self.ui_InfoRow, self.ui_Slider)
            self._fullscreen = True
            self.showFullScreen()
            self.player.setCursor(QtCore.Qt.CursorShape.BlankCursor)
            pos = QtGui.QCursor.pos()
            QtCore.QTimer.singleShot(50, lambda: (QtGui.QCursor.setPos(self.player.mapToGlobal(QtCore.QPoint(pos.x() + 1, pos.y())))))
            self.osdCtrl.enable()

    def _setNormalScreen(self):
        if self._fullscreen:
            self.osdCtrl.disable()
            for widget in self.osdCtrl.releaseWidgets():
                self._mainBox.addWidget(widget)
            self.toolbar.show()
            self.ui_InfoRow.show()
            self.ui_Slider.show()
            self._fullscreen = False
            self.showNormal()
            self.player.restoreCursor()
            self.playlistPanelAction.blockSignals(True)
            self.playlistPanelAction.setChecked(self._panelWasVisible)
            self.playlistPanelAction.blockSignals(False)
            self.playlistPanel.setVisible(self._panelWasVisible)

    def _onLanguageChanged(self, text):
        if len(text) == 0:
            return  # when cleared again...
        idx = self.audioMapping.get(text, (0, 0))
        self.player.setAudio(idx[0])
        if self.settings.hasSubtitles():
            self._onSubtitleChanged(True)
        
    def _prepareNextStream(self, streamData):
        self.player.hideImage()
        isAudio = self.player.isAudioOnly
        isVideo = not isAudio
        path = self.player.mpv.path
        isStill = bool(path) and self.slideshowCtrl.isPicture(path)
        self.languagebox.setEnabled(isVideo)
        self.photoAction.setEnabled(isVideo)
        self.rotateAction.setEnabled(isStill)
        hasPlaylist = self.player.isPlaylist and len(self.player.mpv.playlist) > 1
        self._setNavEnabled(hasPlaylist)
        if not hasPlaylist:
            self.ui_NowPlaying.setText("")
        if hasPlaylist:
            try:
                self.playlistPanel.highlightIndex(self.player.mpv.playlist_pos)
            except Exception:
                pass
        if isStill:
            self.player.spectrumCtrl.stopCapture()
            self.slideshowCtrl.onTrackChanged(path)
            self.playback.onItemLoaded()
            return
        if isAudio:
            self.audioDisplayCtrl.update()
        else:
            self.player.spectrumCtrl.stopCapture()
        if isVideo:
            self._updateLang(streamData)
            if self.settings.hasSubtitles():
                self._onSubtitleChanged(True)
        self.playback.onItemLoaded()


    def _updateLang(self, streamData):
        mute = self.tr("Mute")  # the combo shows the mapping keys - both sides translate together
        self.languagebox.blockSignals(True)
        self.languagebox.clear()
        if not streamData:
            self.audioMapping = {}
            self.audioMapping[mute] = (0, 0)
            self.languagebox.addItem(mute)
        else:
            self.audioMapping = streamData.getLanguageMapping()
            audioCount = len(streamData.allAudioStreams())
            self.audioMapping[mute] = (0, 0)
            akeys = [k for k in self.audioMapping.keys() if self.audioMapping[k][0] >= 0 ]
            if len(akeys) == 1 and audioCount > 0:
                self.audioMapping["AudioPlay"] = (1, 0)
                akeys = ["AudioPlay", mute]

            self.languagebox.addItems(akeys)
        self.languagebox.blockSignals(False)

    # #settings callback 1
    def _onSubtitleChanged(self, isSelected):
        if self.audioMapping:
            idx = (0, 0)
            if isSelected:
                txt = self.languagebox.currentText()
                idx = self.audioMapping.get(txt, (0, 0))
            self.player.setSubtitles(max(0, idx[1]))  # negative means - no subtitle here

    # #settings callback 2
    def _onEQChanged(self, isSelected):
        self.audioDisplayCtrl.update()

    def _onSpectrumModeChanged(self, mode):
        self.player.spectrumCtrl.setMode(mode)

    def _createSlider(self):
        self.ui_Slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        # contribution:
        self.ui_Slider.setStyleSheet(stylesheet())
        
        self.ui_Slider.setMinimum(0)
        self.ui_Slider.setMaximum(self.SLIDER_RESOLUTION)
        self.ui_Slider.setToolTip(self.tr("Time track"))
        self.ui_Slider.setTickInterval(0)
        self.ui_Slider.valueChanged.connect(self._onSliderMoved)
        self.ui_Slider.sliderPressed.connect(self._onSliderPressed)
        self.ui_Slider.sliderReleased.connect(self._onSliderReleased)
        
        self.shortcutSeekRight = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Right), self)
        self.shortcutSeekRight.activated.connect(lambda: self.player.seekRelative(10))
        self.shortcutSeekLeft = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Left), self)
        self.shortcutSeekLeft.activated.connect(lambda: self.player.seekRelative(-10))
        
        self.shortcutPageUp = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_PageUp), self)
        self.shortcutPageUp.activated.connect(lambda: self.player.seekRelative(60))
        
        self.shortcutPageDown = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_PageDown), self)
        self.shortcutPageDown.activated.connect(lambda: self.player.seekRelative(-60))        

    def _showIdleIcon(self):
        iconPath = OSTools().joinPathes(WORK_DIR, "icons", "easyPlay.png")
        self.player.showImage(iconPath)
        self.rotateAction.setEnabled(False)  # the idle icon is not the user's picture
        self._syncTransportActions()

    def _makeLayout(self):
        mainBox = QtWidgets.QVBoxLayout()
        mainBox.setContentsMargins(0, 0, 0, 0)
        mainBox.setSpacing(0)
        contentRow = QtWidgets.QHBoxLayout()
        contentRow.setSpacing(0)
        contentRow.addWidget(self.player, stretch=1)
        contentRow.addWidget(self.playlistPanel)
        mainBox.addLayout(contentRow)
        mainBox.addWidget(self.ui_InfoRow)
        mainBox.addWidget(self.ui_Slider)
        return mainBox
     
    def centerWindow(self):
        frameGm = self.frameGeometry()
        centerPoint = self.screen().availableGeometry().center()
        frameGm.moveCenter(centerPoint)
        self.move(frameGm.topLeft())    
    
    def loadFile(self):
        fileFilter = (
            self.tr("Media & Playlists ({})").format(self.playlistManager.formatExts(MEDIA_EXTENSIONS | PICTURE_EXTENSIONS | PLAYLIST_EXTENSIONS))
            + ";;" + self.tr("Audio & Video ({})").format(self.playlistManager.formatExts(MEDIA_EXTENSIONS))
            + ";;" + self.tr("Pictures ({})").format(self.playlistManager.formatExts(PICTURE_EXTENSIONS))
            + ";;" + self.tr("Playlists ({})").format(self.playlistManager.formatExts(PLAYLIST_EXTENSIONS))
            + ";;" + self.tr("All files (*)")
        )
        result = QtWidgets.QFileDialog.getOpenFileName(parent=self, directory=self.playlistManager.getLastDir(), caption=self.tr("Load Media"), filter=fileFilter)
        if result[0]:
            fn = self.__encodeQString(result)
            self.playlistManager.setLastDir(fn)
            QtCore.QTimer.singleShot(10, lambda: self._switchStream(fn))
            
    
    def _switchStream(self, fn):
        if not fn:
            return
        self.ui_NowPlaying.setText("")
        self._setNavEnabled(False)
        self.playlistManager.setLastDir(fn)
        self.player.hideImage()
        try:
            self.player.setStreamData(fn)
            self.updateWindowTitle(fn)
            if self.player.isPlaylist:
                entries = self.playlistManager.parse(fn)
                name = OSTools().getPathWithoutExtension(OSTools().getFileNameOnly(fn))
                self.playlistPanel.setTracks(entries, name, sourcePath=fn,
                                             rootDir=OSTools().getDirectory(fn))
                self._panelDirty = False
                self.playback.setInitial(playing=True, follow=True)
                if not self.playlistPanel.isVisible():
                    self.playlistPanelAction.setChecked(True)
                self.asyncPlay()
                return
            self._playFolderOf(fn)
            return
        except:
            self._showIdleIcon()
            self.getErrorDialog(self.tr("Invalid file"), self.tr("%s is not a known media file") % (fn), "-").show()
    
    def _playFolderOf(self, fn):
        """Opened from the file manager or typed into the file dialog: show this
        one file, but queue its whole folder tree so next/prev work. A folder, a
        typed name or a stale path owns no file of its own - that plays the
        folder from its first entry. Nothing advances until play is pressed."""
        isDir = OSTools().isDirectory(fn)
        root = fn if isDir else OSTools().getDirectory(fn)
        name = OSTools().getFileNameOnly(root)
        paths = self.playlistManager.scanTree(fn)
        if not paths:
            Log.info("No media in %s", root)
            self.playlistPanel.setTracks([], name, sourcePath=None, rootDir=root)
            self._panelDirty = False
            self._showIdleIcon()
            return
        if fn in paths:
            idx = paths.index(fn)
        elif OSTools().fileExists(fn):
            #an extension the scan does not know - ffmpeg may still decode it
            Log.info("%s is no known media file - queueing it alone", fn)
            paths, idx = [fn], 0
        else:
            Log.info("%s does not exist - playing its folder instead", fn)
            idx = 0
        self.playlistPanel.setTracks(paths, name, sourcePath=None, rootDir=root)
        self._panelDirty = False
        self.player.isPlaylist = True
        # browse mode: once loaded, the item decides - a video plays once, a still holds
        self.playback.setInitial(playing=False, follow=False)
        self.asyncPlay(lambda: self.player.startPlayingList(paths, idx))

    def _setNavEnabled(self, enabled):
        """next/prev live in the toolbar and in the playlist panel - keep them in sync"""
        self.prevAction.setEnabled(enabled)
        self.nextAction.setEnabled(enabled)
        self.playlistPanel.setNavEnabled(enabled)

    def __encodeQString(self, stringTuple):
        text = stringTuple[0]
        return text

    def playVideo(self):
        """transport only: pause/resume what is on screen, or start a finished file over"""
        if not self.playAction.isEnabled():
            return                      # the Space shortcut bypasses the greyed-out button
        if self._isIdleWithPanelTracks():
            self._onPlaylistPlay(self.playlistPanel.currentIndex())
            return
        if not self.playback.isPlaying() and self.player.isEOF() \
                and not self.slideshowCtrl.isShowingStill():
            # an eof'd file cannot be unpaused - play means: start it over
            self.player.seek(0)
            self.playback.setPlaying(True)
            return
        self.playback.toggle()

    def runShow(self):
        """the slideshow button: leave show mode while one runs, else run the list
        from the selected item - or from the top when it ran to its end."""
        if self.playback.follows():
            self.playback.setFollow(False)
            self._syncTransportActions()
            return
        atEnd = self.playback.atEnd() and len(self.playlistPanel.getPaths()) > 1
        idx = 0 if atEnd else self.playlistPanel.currentIndex()
        self._onPlaylistPlay(idx, run=True)

    def _syncTransportActions(self):
        """a still cannot play by itself - only a running show can be paused"""
        running = self.playback.follows()
        self.playAction.setEnabled(not self.slideshowCtrl.isShowingStill() or running)
        self.showAction.setEnabled(bool(self.playlistPanel.getPaths()))
        self.showAction.setChecked(running)
        self.playlistPanel.setShowRunning(running)

    def stopVideo(self):
        """stop where we are: hold the current frame, stop following, leave fullscreen"""
        self.playback.setPlaying(False, follow=False)
        self._setNormalScreen()  # no-op when not fullscreen

    def _isIdleWithPanelTracks(self):
        """play pressed after tracks were added but never started"""
        if not self.player.mpv or not self.playlistPanel.getPaths():
            return False
        return not self.player.mpv.path

    def _onSyncPlayerControls(self, isPlaying):
        self.osdCtrl.setPlaying(isPlaying)
        self._syncTransportActions()
        if isPlaying:
            self.__enableActionsOnVideoPlay(False)
            self.playAction.setIcon(QtGui.QIcon(ICOMAP.ico("playPause")))
            if self.player.isAudioOnly and not self.slideshowCtrl.isShowingStill():
                self.audioDisplayCtrl.update()
                if not HAS_SPECTRUM:
                    self.ui_NowPlaying.setText(self.tr("Spectrum analyzer not available — install numpy"))
        else:
            self.__enableActionsOnVideoPlay(True)
            self.playAction.setIcon(QtGui.QIcon(ICOMAP.ico("playStart")))
            if self.player.isAudioOnly and not self.slideshowCtrl.isShowingStill():
                self.audioDisplayCtrl.suspend()
            else:
                self.player.spectrumCtrl.stopCapture()

    # manual slider - sync with gui    
    def _onSliderPressed(self):
        self._sliderSeeking = True
        self.player.muteForScrub(True)
        #paused during the drag to avoid the keyframe-seek jump - same as VideoCut
        self._scrubWasPlaying = self.player.isPlaying()
        if self._scrubWasPlaying:
            self.player.setPaused(True)

    def _onSliderReleased(self):
        QtCore.QTimer.singleShot(400, self._endSliderSeek)

    #same 400ms delay as the slider-seeking flag, so the last seek finishes before audio returns
    def _endSliderSeek(self):
        self._sliderSeeking = False
        self.player.muteForScrub(False)
        #an item that ran out during the drag must not be resumed
        if self._scrubWasPlaying and not self.player.isEOF():
            self.player.setPaused(False)
        self._scrubWasPlaying = False

    def _onSliderMoved(self, pos):
        if self.player.streamData:
            dur = self.player.duration
        else:
            dur = 0
        if dur == 0:
            relpos = 0
        else:
            relpos = pos / self.SLIDER_RESOLUTION * dur 
        self.player.asyncSeek(relpos)
    
    # running stream - sync with slider
    @pyqtSlot(float)
    def _onSyncSlider(self, timepos):
        if timepos == self.ui_Slider.value():
            return
        if self._sliderSeeking or self.slideshowCtrl.isActive():
            return
        if not self.ui_Slider.isSliderDown():
            self.ui_Slider.blockSignals(True)
            dur = self.player.duration
            if dur == 0:
                sliderPos = 0
            else:
                sliderPos = self.SLIDER_RESOLUTION * timepos / dur
            self.ui_Slider.setSliderPosition(int(sliderPos))
            self.ui_Slider.blockSignals(False)
        s = int(timepos)
        ts = '{:02}:{:02}:{:02}'.format(s // 3600, s % 3600 // 60, s % 60)
        self.ui_InfoLabel.setText(ts + "  \u25C6  " + self.player.durString)
    
    @pyqtSlot(str)
    def _onPlayerError(self, errorMsg):
        Log.error("MPV error: %s", errorMsg)
        self._showIdleIcon()
        self.getErrorDialog(self.tr("Invalid file"), self.tr("Not a valid codec found"), errorMsg).show()
    
    def __enableActionsOnVideoPlay(self, enable):
        self.loadAction.setEnabled(enable)
        
    def __queueStarted(self):  # mpv thread
        self.player.syncPlayStatus.connect(self._onSyncPlayerControls)
        self.player.fileLoaded.connect(lambda: self._prepareNextStream(self.player.streamData))
        self.player.triggerUpdate.connect(self._onSyncSlider)
        self.player.playlistTrackChanged.connect(self.ui_NowPlaying.setText)
        self.player.playlistTrackChanged.connect(self._onTitleChanged)
        self.player.playlistTrackChanged.connect(lambda _: self.playlistPanel.highlightIndex(self.player.mpv.playlist_pos))
        self.player.playlistTrackChanged.connect(self._onTrackChanged)
        self.settings.changeEQ.connect(self._onEQChanged)
        self.settings.changeSub.connect(self._onSubtitleChanged)
        self.settings.changeSpectrum.connect(self._onSpectrumModeChanged)
        self.settings.changeSlideDuration.connect(self.slideshowCtrl.onSlideDurationChanged)
        self.slideshowCtrl.slideEnded.connect(self.playback.onItemEnded)
        self.player.itemEnded.connect(self.playback.onItemEnded)
        self.player.spectrumCtrl.setMode(self.settings.getSpectrumMode())
        self.playlistPanel.requestPlay.connect(self._onPlaylistPlay)
        self.playlistPanel.requestPrev.connect(self.player.prevTrack)
        self.playlistPanel.requestNext.connect(self.player.nextTrack)
        self.playlistPanel.requestNew.connect(self._onPlaylistNew)
        self.playlistPanel.requestShow.connect(self.runShow)
        self.playlistPanel.playlistModified.connect(lambda: setattr(self, '_panelDirty', True))
        QtCore.QTimer.singleShot(10, lambda: self._switchStream(self.player.filePath))

    def _onPlaylistPlay(self, idx, run=False):
        """Double-click (run=False) is navigation: jump there and let the item
        decide - a video plays once, a still holds, a running show keeps
        running. run=True (the play button) runs the list from idx."""
        paths = self.playlistPanel.getPaths()
        if not paths:
            return
        if run:
            self.playback.setInitial(playing=True, follow=True)
        if not self._panelDirty and self.player.isPlaylist:
            alreadyThere = self.player.mpv.playlist_pos == idx
            self.player.jumpToTrack(idx)
            if alreadyThere:
                self.playback.onItemLoaded()  # no track event will fire - apply now
        else:
            self._panelDirty = False
            self.player.isPlaylist = True
            self.player.filePath = None
            self.asyncPlay(lambda: self.player.startPlayingList(paths, idx))

    def _onPlaylistNew(self):
        self._panelDirty = True
        self._setNavEnabled(False)

    def _onTrackChanged(self, _title):
        path = self.player.mpv.path
        if not path or '://' in path:
            return
        if self.playlistThread is not None:
            return
        if self.slideshowCtrl.onTrackChanged(path):
            self.playback.onItemLoaded()  # keep playing / keep paused - never flip
            return
        if path == self.player._probedPath:
            # same file - restore the display, leave transport alone
            if self.playback.isPlaying():
                self.audioDisplayCtrl.update()
            else:
                self.audioDisplayCtrl.suspend()
            return
        self.asyncPlay(self.player._probeCurrentTrack)

    def asyncPlay(self, func=None):
        self.playlistThread = Worker(func or self.player.startPlaying)
        self.playlistThread.finished.connect(self.playlistThread.deleteLater)
        self.playlistThread.finished.connect(lambda: setattr(self, 'playlistThread', None))
        self.playlistThread.start()

    
    def showCodecInfo(self):
        na = "N.A."
        try:
            streamData = self.player.streamData
            if streamData is None:
                path = self.player.mpv.path
                if not path:
                    self.getErrorDialog(self.tr("No info"), self.tr("No stream info available"), "").show()
                    return
                try:
                    streamData = FFStreamProbe(path)
                    self.player.streamData = streamData
                except IOError:
                    self.getErrorDialog(self.tr("No info"), self.tr("Could not read stream info"), "").show()
                    return
            container = streamData.formatInfo;
            videoData = streamData.getVideoStream()
            audioData = streamData.getAudioStream()
            if audioData is None:
                acodec = "N.A."
            else:
                acodec = audioData.getCodec();
            
            if not videoData:
                codec = na
                w = "0"
                h = "0"
                ar = "no Video"
                fr = 0.0
                isInterlaced = False
            else:
                codec = videoData.getCodec()
                w = videoData.getWidth()
                h = videoData.getHeight()
                ar = videoData.getAspectRatio()
                fr = videoData.frameRateAvg()  
                isInterlaced = videoData.isInterlaced()            
                
            s = int(self.player.duration)
            ts = '{:02}:{:02}:{:02}'.format(s // 3600, s % 3600 // 60, s % 60)

            textDS = """<table style="border-collapse: collapse;">
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Container:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Bitrate:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s [kb/s]</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Size:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%.3f [mib]</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>is TS:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Interlaced:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>            
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Video Codec:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Dimension:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%sx%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Aspect:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>FPS:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%.2f</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>Duration:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            <tr>
                <td style="border: 1px solid darkgray; padding: 8px 15px;"><b>AudioPlay codec:</b></td>
                <td style="border: 1px solid darkgray; padding: 8px 15px;">%s</td>
            </tr>
            </table>""" % (container.formatNames()[0], container.getBitRate(), container.getSizeKB() / 1024, streamData.isTransportStream(),isInterlaced, codec, w, h, ar, fr, ts, acodec)

        except:
            Log.exception("Invalid codec format")
            textDS = "<br> " + self.tr("File is broken. Please select a valid file") #No idea how this can happen.
        self.__getInfoDialog(textDS).show()

    def __getInfoDialog(self, text):
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(self.tr("Media Info"))
        layout = QtWidgets.QVBoxLayout(dlg)
        label = QtWidgets.QLabel(text)
        label.sizePolicy = QtWidgets.QSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        label.setSizePolicy(label.sizePolicy)
        label.setMinimumSize(QtCore.QSize(450, 40))
        layout.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetFixedSize)
        layout.addWidget(label)
        return dlg        

    def getMessageDialog(self, text, infoText):
        dlg = QtWidgets.QMessageBox(self)
        dlg.setIcon(QtWidgets.QMessageBox.Icon.Information)
        dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(self.tr("Notice"))
        dlg.setText(text)
        dlg.setInformativeText(infoText)
        dlg.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        # Workaround to resize a qt dialog. WTF!
        spacer = QtWidgets.QSpacerItem(300, 0, QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Expanding)
        layout = dlg.layout()
        layout.addItem(spacer, layout.rowCount(), 0, 1, layout.columnCount())
        return dlg

    def getErrorDialog(self, text, infoText, detailedText):
        dlg = QtWidgets.QMessageBox(self)
        dlg.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(self.tr("Error"))
        dlg.setText(text)
        dlg.setInformativeText(infoText)
        dlg.setDetailedText(detailedText)
        dlg.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        spacer = QtWidgets.QSpacerItem(300, 0, QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Expanding)
        layout = dlg.layout()
        layout.addItem(spacer, layout.rowCount(), 0, 1, layout.columnCount())
        return dlg

    def updateWindowTitle(self, fnName):
        self.setWindowLabel(FFMPEGTools.OSTools().getFileNameOnly(fnName))

    def setWindowLabel(self, text):
        self.setWindowTitle(AppName + " - " + text)

    def _onTitleChanged(self, title):
        """Follow the media title - it falls back to the file name when a track
        carries no metadata. Streams are skipped: their ICY updates would rewrite
        the title on every song. Those still reach ui_NowPlaying."""
        path = self.player.mpv.path
        if not path or '://' in path or not title:
            return
        self.setWindowLabel(title)

    def closeEvent(self, __event: QCloseEvent) -> None:
        self.player.closePending = True
        self.player.spectrumCtrl.stopCapture()  # stop parec thread before Qt destroys child widgets
        if self.playlistThread is not None:
            self.playlistThread.wait(3000)


class Worker(QThread):
    done = pyqtSignal()

    def __init__(self, func, *args, **kwargs):
        QThread.__init__(self)
        self.function = func
        self.arguments = args
        self.kwargs = kwargs

    def run(self):
        try:
            self.function(*self.arguments, **self.kwargs)
            # self.function()
        except Exception as ex:
            Log.exception("***Error in Worker*** %s", ex)
        finally:
            self.done.emit()


class SettingsModel(QtCore.QObject):
    changeSub = pyqtSignal(object)
    changeEQ = pyqtSignal(object)
    changeSpectrum = pyqtSignal(str)
    changeSlideDuration = pyqtSignal(int)

    def __init__(self, mainframe):
        # keep flags- save them later
        super(SettingsModel, self).__init__()
        self.iconSet = ep_config.get("icoSet", IconMapper.DEFAULT)
        self.showEQ = ep_config.getBoolean("showEQ", True)
        self.mainFrame = mainframe
        self.showSubs = ep_config.getBoolean("subtitles", False)  # id if subtitle should be presented. mpv only
        self.spectrumMode = ep_config.get("spectrumMode", "heat")
        self.softwareRender = ep_config.getBoolean("softwareRender", False)
        self.slideDuration = ep_config.getInt("slideDuration", SLIDE_DURATION)
        self.isoCodes = []
    
    def sync(self):
        if self.showEQ:
            ep_config.set("showEQ", "True")
        else:
            ep_config.set("showEQ", "False")
        
        if self.showSubs:
            ep_config.set("subtitles", "True")
        else:
            ep_config.set("subtitles", "False")
        
        ep_config.set("spectrumMode", self.spectrumMode)
        ep_config.set("softwareRender", str(self.softwareRender))
        ep_config.set("slideDuration", str(self.slideDuration))
        # SET the icoset
        ep_config.set("icoSet", self.iconSet)
        
    def __update(self):
        self.sync()        
        ep_config.store()
        
    def hasSubtitles(self):
        return self.showSubs
    
    def hasEQ(self):
        return self.showEQ

    def setEQ(self, aBool):
        self.showEQ = aBool
        self.__update()
        self.changeEQ.emit(aBool)
        
    def setSubtitle(self, aBool):
        self.showSubs = aBool
        self.__update()
        self.changeSub.emit(aBool)   
        
    def setIconSet(self, icoType):
        self.iconSet = icoType
        self.__update()

    def getSpectrumMode(self):
        return self.spectrumMode

    def setSpectrumMode(self, mode):
        self.spectrumMode = mode
        self.__update()
        self.changeSpectrum.emit(mode)

    def hasSoftwareRender(self):
        return self.softwareRender

    def setSoftwareRender(self, aBool):
        self.softwareRender = aBool
        self.__update()

    def getSlideDuration(self):
        return self.slideDuration

    def setSlideDuration(self, seconds):
        self.slideDuration = seconds
        self.__update()
        self.changeSlideDuration.emit(seconds)

class SettingsDialog(QtWidgets.QDialog):

    def __init__(self, parent, model):
        """Init UI."""
        super(SettingsDialog, self).__init__(parent)
        self.model = model
        self.runsVirtual = getattr(parent, 'isVirtual', False)
        self.init_ui()

    def init_ui(self):
        self.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        self.setWindowTitle(self.tr("Settings"))

        outBox = QtWidgets.QVBoxLayout()
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        versionBox = QtWidgets.QHBoxLayout()
        lbl = QtWidgets.QLabel(self.tr("Version:"))
        ver = QtWidgets.QLabel(Version)
        versionBox.addStretch(1)
        versionBox.addWidget(lbl)
        versionBox.addWidget(ver)
        versionBox.addStretch(1)
 
        frame1 = QtWidgets.QFrame()
        frame1.setFrameStyle(QtWidgets.QFrame.Shape.Box | QtWidgets.QFrame.Shadow.Sunken)
        frame1.setLineWidth(1)
        frame2 = QtWidgets.QGroupBox(self.tr("Requires restart"))

        self.showEQ = QtWidgets.QCheckBox(self.tr("Show EQ - AudioPlay only"))
        self.showEQ.setToolTip(self.tr("Display an EQ on music"))
        self.showEQ.setChecked(self.model.hasEQ())
        self.showEQ.stateChanged.connect(self._onEQChanged)

        spectrumLabel = QtWidgets.QLabel(self.tr("Spectrum color:"))
        self.spectrumMode = QtWidgets.QComboBox()
        for m in SpectrumOverlay.BAR_COLORS:
            self.spectrumMode.addItem(m)
        self.spectrumMode.setCurrentText(self.model.getSpectrumMode())
        self.spectrumMode.currentTextChanged.connect(self._onSpectrumModeChanged)

        self.showSub = QtWidgets.QCheckBox(self.tr("Show subtitles"))
        self.showSub.setToolTip(self.tr("Toggle show subtitles"))
        self.showSub.setChecked(self.model.hasSubtitles())
        self.showSub.stateChanged.connect(self._onSubChanged)
        
        self.softwareRender = QtWidgets.QCheckBox(self.tr("Software rendering (slow or virtual hardware)"))
        self.softwareRender.setToolTip(self.tr("Enables compatibility mode for older or virtual hardware — restart to take effect"))
        self.softwareRender.setChecked(self.model.hasSoftwareRender())
        self.softwareRender.stateChanged.connect(self._onSoftwareRenderChanged)
        if self.runsVirtual and not self.model.hasSoftwareRender():
            # started with -v: show what is actually running, but do not write it
            # to the config - blockSignals keeps setChecked from persisting it
            self.softwareRender.blockSignals(True)
            self.softwareRender.setChecked(True)
            self.softwareRender.blockSignals(False)
            self.softwareRender.setEnabled(False)
            self.softwareRender.setToolTip(self.tr("Forced by -v for this run - the stored setting is unchanged"))

        # lbl = QtWidgets.QLabel("< Icon theme")
        self.setIconTheme = QtWidgets.QComboBox()
        for item in ICOMAP.themes():
            self.setIconTheme.addItem(self._themeLabel(item), item)
        self.setIconTheme.setCurrentIndex(max(0, self.setIconTheme.findData(self.model.iconSet)))
        self.setIconTheme.currentIndexChanged.connect(self._onIconThemeChanged)
        self.setIconTheme.setToolTip(self.tr("Select icon theme - restart to take effect"))

        clickBox = QtWidgets.QVBoxLayout(frame1)
        self.slideDuration = QtWidgets.QSpinBox()
        self.slideDuration.setRange(1, 3600)
        self.slideDuration.setSuffix(self.tr(" sec"))
        self.slideDuration.setValue(self.model.getSlideDuration())
        self.slideDuration.setToolTip(self.tr("How long each image is shown in a slideshow playlist"))
        self.slideDuration.valueChanged.connect(self._onSlideDurationChanged)
        slideDurationBox = QtWidgets.QHBoxLayout()
        slideDurationBox.addWidget(QtWidgets.QLabel(self.tr("Slideshow image duration:")))
        slideDurationBox.addWidget(self.slideDuration)
        slideDurationBox.addStretch(1)

        clickBox.addWidget(self.showEQ)
        clickBox.addWidget(spectrumLabel)
        clickBox.addWidget(self.spectrumMode)
        clickBox.addWidget(self.showSub)
        clickBox.addLayout(slideDurationBox)

        iconThemeBox = QtWidgets.QHBoxLayout()
        iconThemeBox.addWidget(QtWidgets.QLabel(self.tr("Icon theme:")))
        iconThemeBox.addWidget(self.setIconTheme)

        subBox = QtWidgets.QVBoxLayout(frame2)
        subBox.addWidget(self.softwareRender)
        subBox.addLayout(iconThemeBox)
        
        outBox.addLayout(versionBox)
        outBox.addWidget(frame1)
        outBox.addWidget(frame2)
        self.setLayout(outBox)
        # make it wider...
        self.setMinimumSize(550, 0)
   
    def _onSubChanged(self, showsub):
        self.model.setSubtitle(showsub)

    def _onSoftwareRenderChanged(self, val):
        self.model.setSoftwareRender(QtCore.Qt.CheckState.Checked.value == val)

    def _onEQChanged(self, aBool):
        self.model.setEQ(QtCore.Qt.CheckState.Checked.value == aBool)

    def _onSpectrumModeChanged(self, text):
        self.model.setSpectrumMode(text)

    #the combo shows a name, the config keeps the icomap.json key
    def _themeLabel(self, key):
        labels = {"default": self.tr("Normal"),
                  "flat(light)": self.tr("Flat(light)"),
                  "flat(dark)": self.tr("Flat(dark)")}
        return labels.get(key, key)

    def _onIconThemeChanged(self, index):
        self.model.setIconSet(self.setIconTheme.itemData(index))

    def _onSlideDurationChanged(self, seconds):
        self.model.setSlideDuration(seconds)


class IconMapper():
    DEFAULT = "default"

    def __init__(self, section="default"):
        self.section = section
        self._read()
        
    def _read(self):
        ipath = OSTools().joinPathes(WORK_DIR, "icons", "icomap.json")
        with open(ipath) as fn:
            self.map = json.load(fn)
            
    def ico(self, name, section=None):
        key = name.strip()
        submap = self.map.get(section or self.section, None)
        if not submap:
            submap = self.map[self.DEFAULT]
        return submap.get(key, self.getDefault(key))
     
    def getDefault(self, name):
        return self.map[self.DEFAULT].get(name, "")   
    
    def themes(self):
        return self.map.keys()


def handle_exception(exc_type, exc_value, exc_traceback):
    """ handle all exceptions """
    infoText = str(exc_value)
    detailText = "*".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    Log.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
    if WIN is not None:
        WIN.getErrorDialog("Unexpected error", infoText, detailText).show()


def parseOptions(args):
    res = {}
    res["logConsole"] = False
    res["file"] = None
    res["virtual"]=False
    try:
        opts, args = getopt.getopt(args[1:], "cdv", ["console", "debug", "virtual"])
        if len(args) == 1:
            res["file"] = args[0]
        else:
            res["file"] = None
    except getopt.GetoptError as err:
        print(err)
        sys.exit(2)
    
    for o, __ in opts:
        if o in ("-d", "--debug"):
            FFMPEGTools.setLogLevel("Debug")
        elif o in ("-c", "--console"):
            res["logConsole"] = True
        elif o in ("-v","--virtual"):
            res["virtual"]=True            
        else:
            print("Undef:", o) 
    return res


def stylesheet():
    # return "QSlider{margin:1px;padding:1px;background:yellow}" #to view the focus border QSlider:focus{border: 1px solid  #000}
    # No focus and no ticks are available using stylesheets.

    return """
        QSlider:horizontal{
            margin:1px;padding:1px;
        }
        
        QSlider:focus{border: 1px dotted #bbf}
        
        QSlider::groove:horizontal {
        border: 1px solid #bbb;
        background: white;
        height: 8px;
        border-radius: 4px;
        }
        
        QSlider::sub-page:horizontal {
        background: qlineargradient(x1: 0, y1: 0.2, x2: 1, y2: 1,
            stop: 0 #bbf, stop: 1 #55f);
        border: 1px solid #777;
        height: 10px;
        border-radius: 4px;
        }
        
        QSlider::add-page:horizontal {
        background: #fff;
        border: 1px solid #777;
        height: 10px;
        border-radius: 4px;
        }
        
        QSlider::handle:horizontal {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
            stop:0 #eee, stop:1 #ccc);
        border: 1px solid #777;
        width: 13px;
        margin: -4px 0;
        border-radius: 4px;
        }
        
        QSlider::handle:horizontal:hover {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
            stop:0 #fff, stop:1 #ddd);
        border: 1px solid #444;
        border-radius: 4px;
        }
        
        QSlider::sub-page:horizontal:disabled {
        background: #bbb;
        border-color: #999;
        }
        
        QSlider::add-page:horizontal:disabled {
        background: #eee;
        border-color: #999;
        }
        
        QSlider::handle:horizontal:disabled {
        background: #eee;
        border: 1px solid #aaa;
        border-radius: 4px;
        }"""


def getAppIcon():
    return QtGui.QIcon('icons/easyPlay.svg')


def _installTranslators(app):
    """UI language: 'language' in ep.ini wins, else the system locale. There is no
    setting for it - who wants another language writes language = fr into ep.ini"""
    name = ep_config.get("language", "")
    loc = QtCore.QLocale(name) if name else QtCore.QLocale.system()
    qtDir = QtCore.QLibraryInfo.path(QtCore.QLibraryInfo.LibraryPath.TranslationsPath)
    app._translators = []  # installTranslator keeps no reference of its own
    for catalog, directory in ((AppName, OSTools().joinPathes(WORK_DIR, "i18n")), ("qtbase", qtDir)):
        translator = QtCore.QTranslator()
        if translator.load(loc, catalog, "_", directory, ".qm"):
            app.installTranslator(translator)
            app._translators.append(translator)
    Log.info("UI language: %s", loc.name())


def main():
    try:
        global ICOMAP 
        global WIN 
        global ep_config
        wd = OSTools().getLocalPath(__file__)
        localPath = OSTools().getActiveDirectory()
        OSTools().setMainWorkDir(wd)
        ep_config = ConfigAccessor(AppName, "ep.ini")  # folder,name&section
        ep_config.read();    
        ICOMAP = IconMapper(ep_config.get("icoSet", "default"))
        Playlist.init(ep_config, ICOMAP)
        Osd.init(ICOMAP)
        argv = sys.argv
        res = parseOptions(argv)
        res["virtual"] = res["virtual"] or ep_config.getBoolean("softwareRender", False)
        FFMPEGTools.setupRotatingLogger(AppName, res["logConsole"], "EasyPlayer")
        de = OSTools().currentDesktop()
        if de not in OSTools.QT_DESKTOPS:        
            OSTools().setGTKEnvironment()
            Log.info("GTK based - switched to QT_QPA_PLATFORM = xcb" )
        OSTools().setEnv('QT_LOGGING_RULES', 'qt.svg=false')
        if GPUTools.needsEglContext(res["virtual"]):
            OSTools().setEnv('QT_XCB_GL_INTEGRATION', 'xcb_egl')  # vaapi dmabuf interop needs EGL
            Log.info("vaapi zero-copy - switched to EGL context")
        app = QApplication(argv)
        app._sigTimer = installSigIntHandler(app)
        
        # Set the application name (this sets WM_CLASS)
        app.setApplicationName(AppName)
        # Link to your desktop file (important for GNOME)
        app.setDesktopFileName(AppName)
        _installTranslators(app)

        locale.setlocale(locale.LC_NUMERIC, "C")
        fn = res["file"]
        if fn is None:
            WIN = MainFrame(app,None,res['virtual'])  # keep python reference!
        else:
            if not OSTools().isAbsolute(fn):
                fn = OSTools().joinPathes(localPath, fn)
            WIN = MainFrame(app, fn, res['virtual']) 
        app.exec()
    except:
        Log.exception("Error in main:")
        # ex_type, ex_value, ex_traceback
        sys_tuple = sys.exc_info()
        QtWidgets.QMessageBox.critical(None, "Error!", str(sys_tuple[1]))        


if __name__ == '__main__':
    sys.excepthook = handle_exception
    sys.exit(main())
