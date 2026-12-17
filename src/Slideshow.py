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

from PyQt6 import QtWidgets, QtCore, QtGui
import subprocess
import FFMPEGTools
from FFMPEGTools import OSTools, FFmpegPicture

Log = FFMPEGTools.Log

#.avif/.heic/.heif usually have no Qt plugin - ImageOverlay falls back to ffmpeg
PICTURE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp', '.tiff', '.tif',
                      '.avif', '.heic', '.heif', '.svg', '.svgz'}


class PictureRotator:
    """Writes a quarter turn back into the picture file. JPEG and TIFF get the
    EXIF orientation tag written - no pixel is touched - everything else Qt can
    write has its pixels rewritten. Formats that are neither stay on screen only."""
    EXIF_FORMATS = {'.jpg', '.jpeg', '.tif', '.tiff'}
    #each EXIF orientation is a mirror followed by a rotation - a turn only adds to the rotation
    _ROTATION = {1: 0, 2: 0, 7: 90, 6: 90, 4: 180, 3: 180, 5: 270, 8: 270}
    _MIRRORED = {2, 4, 5, 7}
    _PLAIN = {0: 1, 90: 6, 180: 3, 270: 8}
    _FLIPPED = {0: 2, 90: 7, 180: 4, 270: 5}

    def save(self, path, degrees, image):
        """True when the turn reached the file"""
        ext = OSTools().getExtension(path).lower()
        if ext in self.EXIF_FORMATS:
            return self._writeOrientation(path, degrees)
        if image is None or image.isNull():
            return False
        writable = [bytes(f).decode() for f in QtGui.QImageWriter.supportedImageFormats()]
        if ext.lstrip('.') not in writable:
            Log.info("no writer for %s - the turn stays on screen", ext)
            return False
        return image.save(path)

    def _writeOrientation(self, path, degrees):
        current = self._readOrientation(path)
        if current is None:
            return False
        turned = (self._ROTATION.get(current, 0) + degrees) % 360
        table = self._FLIPPED if current in self._MIRRORED else self._PLAIN
        return self._exiv2(["-M", "set Exif.Image.Orientation Short %d" % table[turned], path])

    def _readOrientation(self, path):
        """the tag, 1 when the file carries none, None when exiv2 is missing"""
        try:
            out = subprocess.run(["exiv2", "-g", "Exif.Image.Orientation", "-Pv", "pr", path],
                                 capture_output=True, text=True)
        except OSError:
            Log.info("exiv2 not installed - no lossless rotation for %s", path)
            return None
        if out.returncode != 0:
            return 1  # no tag yet, exiv2 creates one
        try:
            return int(out.stdout.strip())
        except ValueError:
            return 1

    def _exiv2(self, args):
        try:
            res = subprocess.run(["exiv2"] + args, capture_output=True, text=True)
        except OSError:
            Log.info("exiv2 not installed - no lossless rotation")
            return False
        if res.returncode != 0:
            Log.info("exiv2 failed: %s", res.stderr.strip()[:200])
            return False
        return True


class ImageOverlay(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._pixmap = None
        self._display = None  # _pixmap after the quarter turns
        self._rotation = 0
        self._factor = 1.0
        self._panX = 0.0
        self._panY = 0.0

    def setImage(self, path):
        self._pixmap = self._load(path)
        self._rotation = 0  # the reader already applied the file's own orientation
        self._display = self._pixmap
        self.resetTransform()

    def _load(self, path):
        """Qt first; anything it has no plugin for goes through ffmpeg"""
        reader = QtGui.QImageReader(path)
        reader.setAutoTransform(True)  # honour the EXIF orientation tag
        image = reader.read()
        if not image.isNull():
            return QtGui.QPixmap.fromImage(image)
        raw = FFmpegPicture.decodeStill(path)
        if not raw:
            Log.info("no decoder for %s", path)
            return QtGui.QPixmap()
        decoded = QtGui.QPixmap()
        decoded.loadFromData(raw, "PNG")
        return decoded

    def clearImage(self):
        self._pixmap = None
        self._display = None
        self._rotation = 0
        self.resetTransform()

    #quarter turns clockwise, applied to the pixmap so fit/zoom/pan keep working
    def rotate(self, degrees):
        if not self._pixmap or self._pixmap.isNull():
            return 0
        self._rotation = (self._rotation + degrees) % 360
        self._display = self._pixmap.transformed(QtGui.QTransform().rotate(self._rotation),
                                                 QtCore.Qt.TransformationMode.SmoothTransformation)
        self.resetTransform()  # a turned picture starts unzoomed
        self.update()
        return self._rotation

    #the whole picture as shown, for writing it back
    def rotatedImage(self):
        if not self._display or self._display.isNull():
            return None
        return self._display.toImage()

    def resetTransform(self):
        self.setTransform(1.0, 0.0, 0.0)

    def setTransform(self, factor, panX, panY):
        """same geometry model as mpv: fit, scaled by factor, shifted by pan*scaled"""
        self._factor = factor
        self._panX = panX
        self._panY = panY
        self.update()

    def imageSize(self):
        if self._display and not self._display.isNull():
            return self._display.width(), self._display.height()
        return None, None

    #source rect on screen and where it lands - fit, scaled by factor, shifted by pan
    def _mapping(self):
        srcW, srcH = self.imageSize()
        w, h = self.width(), self.height()
        if not srcW or w < 1 or h < 1:
            return None, None
        fit = min(w / srcW, h / srcH)
        sizeX, sizeY = srcW * fit * self._factor, srcH * fit * self._factor
        startX = (w - sizeX) / 2 + self._panX * sizeX
        startY = (h - sizeY) / 2 + self._panY * sizeY
        u0, u1 = self._visibleRange(startX, sizeX, w)
        v0, v1 = self._visibleRange(startY, sizeY, h)
        src = QtCore.QRectF(u0 * srcW, v0 * srcH, (u1 - u0) * srcW, (v1 - v0) * srcH)
        dst = QtCore.QRectF(startX + u0 * sizeX, startY + v0 * sizeY,
                            (u1 - u0) * sizeX, (v1 - v0) * sizeY)
        return src, dst

    #the picture on screen at its own resolution - no borders, no scaling
    def visibleImage(self):
        src, _ = self._mapping()
        if src is None:
            return None
        return self._display.copy(src.toAlignedRect()).toImage()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtCore.Qt.GlobalColor.black)
        src, dst = self._mapping()
        if src is not None:
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap(dst, self._display, src)
        painter.end()

    def _visibleRange(self, start, size, winSize):
        """source fraction that lands inside the widget - keeps a deep zoom
        from scaling the whole pixmap"""
        lo = max(0.0, min(1.0, -start / size))
        hi = max(0.0, min(1.0, (winSize - start) / size))
        return lo, hi


class SlideshowController(QtCore.QObject):
    """Shows stills and times them. It owns no play/pause state - PlaybackController
    starts and stops it, and is told when a slide has run its course."""
    slideEnded = QtCore.pyqtSignal()

    def __init__(self, player, mainframe):
        super().__init__()
        self._player = player
        self._ui_Slider = mainframe.ui_Slider
        self._ui_InfoLabel = mainframe.ui_InfoLabel
        self._settings = mainframe.settings
        self._SLIDER_RESOLUTION = mainframe.SLIDER_RESOLUTION
        self._active = False
        self._currentPath = None
        self._slideTimer = QtCore.QTimer(self)
        self._slideTimer.setSingleShot(True)
        self._slideTimer.timeout.connect(self._onSlideTimeout)
        self._rotator = PictureRotator()

    def isActive(self):
        return self._active

    def isShowingStill(self):
        return self._active

    def isOverlayVisible(self):
        return self._player._imageOverlay.isVisible()

    def isPicture(self, path):
        return OSTools().getExtension(path).lower() in PICTURE_EXTENSIONS

    def rotate(self, degrees):
        """turns the still on screen and writes the turn back. Returns the path
        that could not be written, None when there was nothing to do or it worked"""
        overlay = self._player._imageOverlay
        path = self._currentPath
        if not self._active or not path:
            return None
        overlay.rotate(degrees)
        if self._rotator.save(path, degrees, overlay.rotatedImage()):
            return None
        Log.info("rotation not saved: %s", path)
        return path

    def setRunning(self, running):
        """arm or disarm the slide timer - the only transport control this class has"""
        if not running:
            self._slideTimer.stop()
            return
        if self._active:
            self._slideTimer.start(self._settings.getSlideDuration() * 1000)

    def onTrackChanged(self, path):
        """Returns True if handled as a slide, False if caller should handle it."""
        if self.isPicture(path):
            if self._active and path == self._currentPath:
                return True
            self._currentPath = path
            self._active = True
            self._slideTimer.stop()
            self._player.showImage(path)
            QtCore.QTimer.singleShot(50, self._updateSlideProgress)
            return True
        self._active = False
        self._currentPath = None
        self._player.hideImage()
        self._slideTimer.stop()
        return False

    def onSlideDurationChanged(self, seconds):
        if self._slideTimer.isActive():
            self._slideTimer.setInterval(seconds * 1000)

    def _onSlideTimeout(self):
        self.slideEnded.emit()

    def _updateSlideProgress(self):
        """A still has no duration, so the label counts slides instead of faking
        a clock from the slide interval - that read as a media time and counted
        every playlist entry, videos included. Audio and video keep their real
        time and duration, written by MainFrame._onSyncSlider."""
        pos = self._player.mpv.playlist_pos or 0
        count = len(self._player.mpv.playlist)
        if count > 0:
            # first item at zero, last at full - position, not slides completed
            sliderPos = 0 if count < 2 else int(self._SLIDER_RESOLUTION * pos / (count - 1))
            self._ui_Slider.blockSignals(True)
            self._ui_Slider.setSliderPosition(sliderPos)
            self._ui_Slider.blockSignals(False)
            self._ui_InfoLabel.setText("%d / %d" % (pos + 1, count))
