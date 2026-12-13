"""The two buttons: play is transport, the slideshow button runs the list.

playVideo pauses or resumes whatever is on screen and starts a finished file
over - it never advances the list and never starts a show. runShow is the
slideshow button on the toolbar and in the panel: it runs the list from the
selected item, or from the top when nothing is selected.
_syncTransportActions greys out play while a still is on screen and no show is
running, because an image cannot play by itself.
_onPlaylistPlay is navigation on double-click (run=False) and "run the list"
for the slideshow button (run=True). The real methods are bound onto small
harnesses so the branching is tested, not a copy of it.
"""
import unittest
import support

support.initPlaylistModule()

import Playlist          # noqa: E402
from EasyPlayer import MainFrame  # noqa: E402


class StubMpv:
    def __init__(self, path):
        self.path = path
        self.playlist_pos = 0


class StubPlayer:
    def __init__(self, path, eof=False, hasNext=False):
        self.mpv = StubMpv(path)
        self._eof = eof
        self._hasNext = hasNext
        self.stepped = 0
        self.jumped = None
        self.seeked = None

    def isEOF(self):
        return self._eof

    def hasNextTrack(self):
        return self._hasNext

    def nextTrack(self):
        self.stepped += 1

    def jumpToTrack(self, idx):
        self.jumped = idx
        self.mpv.playlist_pos = idx

    def seek(self, seconds):
        self.seeked = seconds


class StubPlayback:
    def __init__(self, playing=False, follow=False, atEnd=False):
        self._playing = playing
        self._follow = follow
        self._atEnd = atEnd
        self.toggled = False
        self.initial = None
        self.loadedCalls = 0
        self.playingCalls = []

    def isPlaying(self):
        return self._playing

    def follows(self):
        return self._follow

    def atEnd(self):
        return self._atEnd

    def setFollow(self, follow):
        self._follow = follow

    def toggle(self):
        self.toggled = True

    def setInitial(self, playing, follow):
        self.initial = (playing, follow)

    def setPlaying(self, playing):
        self.playingCalls.append(playing)

    def onItemLoaded(self):
        self.loadedCalls += 1


class StubSlideshow:
    def __init__(self, showingStill=False):
        self._showingStill = showingStill

    def isShowingStill(self):
        return self._showingStill


class StubAction:
    """the enabled and checked flags - all that playVideo and the sync touch"""

    def __init__(self, enabled=True):
        self._enabled = enabled
        self._checked = False

    def isEnabled(self):
        return self._enabled

    def setEnabled(self, enabled):
        self._enabled = enabled

    def isChecked(self):
        return self._checked

    def setChecked(self, checked):
        self._checked = checked


class PlayVideoHarness:
    playVideo = MainFrame.playVideo
    runShow = MainFrame.runShow
    _syncTransportActions = MainFrame._syncTransportActions
    _isIdleWithPanelTracks = MainFrame._isIdleWithPanelTracks

    def __init__(self, loadedPath=None, tracks=(), eof=False, hasNext=False,
                 playing=False, follow=False, showingStill=False,
                 playEnabled=True, atEnd=False):
        self.player = StubPlayer(loadedPath, eof=eof, hasNext=hasNext)
        self.playback = StubPlayback(playing=playing, follow=follow, atEnd=atEnd)
        self.slideshowCtrl = StubSlideshow(showingStill=showingStill)
        self.playAction = StubAction(enabled=playEnabled)
        self.showAction = StubAction()
        self.playlistPanel = Playlist.PlaylistPanel()
        self.playlistPanel.addPaths(list(tracks))
        self.started = None

    def _onPlaylistPlay(self, index, run=False):
        self.started = (index, run)

    def outcome(self):
        if self.started is not None:
            return 'start(idx=%d, run=%s)' % self.started
        if self.player.seeked is not None:
            return 'replay'
        if self.player.stepped:
            return 'runOnFromNext'
        return 'toggle' if self.playback.toggled else 'nothing'


class PlayVideoBranchTest(unittest.TestCase):
    """play is transport only - it must never walk the list"""

    def setUp(self):
        support.app()
        self.tracks = [support.media('a.png'), support.media('b.png')]

    def play(self, **kwargs):
        harness = PlayVideoHarness(**kwargs)
        harness.playVideo()
        return harness

    def test_loadsTracksThatWereNeverPlayed(self):
        """tracks dropped into the panel, nothing loaded: play loads the
        selected one and lets the item decide - it does not run the list"""
        harness = self.play(tracks=self.tracks)
        self.assertEqual(harness.outcome(), 'start(idx=0, run=False)')

    def test_loadsTheSelectedRow(self):
        harness = PlayVideoHarness(tracks=self.tracks)
        harness.playlistPanel.trackList.setCurrentRow(1)
        harness.playVideo()
        self.assertEqual(harness.outcome(), 'start(idx=1, run=False)')

    def test_togglesWhenSomethingIsLoaded(self):
        harness = self.play(loadedPath=support.media('movie.mkv'), tracks=self.tracks)
        self.assertEqual(harness.outcome(), 'toggle')

    def test_togglesWithAnEmptyPanel(self):
        harness = self.play(tracks=())
        self.assertEqual(harness.outcome(), 'toggle')

    def test_replaysAFinishedVideo(self):
        """an eof'd file cannot be unpaused - play starts it over"""
        harness = self.play(loadedPath=support.media('movie.mkv'),
                            tracks=self.tracks, eof=True, hasNext=True)
        self.assertEqual(harness.outcome(), 'replay')
        self.assertEqual(harness.player.seeked, 0)
        self.assertEqual(harness.playback.playingCalls, [True])
        self.assertEqual(harness.player.stepped, 0, 'play must not advance')

    def test_eofWhilePlayingDoesNotReplay(self):
        """the replay branch is for the stopped state only"""
        harness = self.play(loadedPath=support.media('movie.mkv'),
                            tracks=self.tracks, eof=True, hasNext=True,
                            playing=True)
        self.assertEqual(harness.outcome(), 'toggle')

    def test_aStillAtEofIsNotReplayed(self):
        """mpv reports eof-reached for a still as soon as it loads - that is a
        decoder artefact, not an item that ran out"""
        harness = self.play(loadedPath=support.media('a.png'),
                            tracks=self.tracks, eof=True, hasNext=True,
                            showingStill=True)
        self.assertEqual(harness.outcome(), 'toggle')
        self.assertIsNone(harness.player.seeked, 'a still must not be seeked')

    def test_theShortcutObeysTheGreyedOutButton(self):
        """Space reaches playVideo even when the action is disabled"""
        harness = self.play(loadedPath=support.media('a.png'), tracks=self.tracks,
                            showingStill=True, playEnabled=False)
        self.assertEqual(harness.outcome(), 'nothing')


class SlideshowButtonTest(unittest.TestCase):
    """the slideshow button runs the list, wherever it is pressed"""

    def setUp(self):
        support.app()
        self.tracks = [support.media('a.png'), support.media('b.png')]

    def test_runsFromTheSelectedItem(self):
        harness = PlayVideoHarness(tracks=self.tracks)
        harness.playlistPanel.trackList.setCurrentRow(1)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'start(idx=1, run=True)')

    def test_runsFromTheTopWithoutASelection(self):
        harness = PlayVideoHarness(tracks=self.tracks)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'start(idx=0, run=True)')

    def test_runsEvenWhileAVideoPlays(self):
        """pressing it mid-video starts the show, it is not a toggle"""
        harness = PlayVideoHarness(loadedPath=support.media('movie.mkv'),
                                   tracks=self.tracks, playing=True)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'start(idx=0, run=True)')

    def test_aFinishedListStartsOver(self):
        """the panel highlights the last track when the show ends - pressing
        the button there must not re-run that one item"""
        harness = PlayVideoHarness(tracks=self.tracks, atEnd=True)
        harness.playlistPanel.trackList.setCurrentRow(1)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'start(idx=0, run=True)')

    def test_aSelectionMidListIsHonoured(self):
        """not at the end, so the selected row wins"""
        harness = PlayVideoHarness(tracks=self.tracks, atEnd=False)
        harness.playlistPanel.trackList.setCurrentRow(1)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'start(idx=1, run=True)')

    def test_pressingItWhileRunningLeavesShowMode(self):
        """it is a toggle: follow goes off and nothing is restarted"""
        harness = PlayVideoHarness(loadedPath=support.media('movie.mkv'),
                                   tracks=self.tracks, playing=True, follow=True)
        harness.runShow()
        self.assertEqual(harness.outcome(), 'nothing', 'must not restart the list')
        self.assertFalse(harness.playback.follows(), 'show mode is off')
        self.assertFalse(harness.showAction.isChecked(), 'and the button shows it')


class TransportActionTest(unittest.TestCase):
    """play is greyed out when there is nothing it could do"""

    def setUp(self):
        support.app()
        self.tracks = [support.media('a.png'), support.media('b.png')]

    def sync(self, **kwargs):
        harness = PlayVideoHarness(**kwargs)
        harness._syncTransportActions()
        return harness

    def test_stillWithoutAShowDisablesPlay(self):
        harness = self.sync(tracks=self.tracks, showingStill=True, follow=False)
        self.assertFalse(harness.playAction.isEnabled(),
                         'a browsed picture cannot play by itself')

    def test_aPausedShowKeepsPlayEnabled(self):
        """follow is kept across a pause, so the show can be resumed"""
        harness = self.sync(tracks=self.tracks, showingStill=True, follow=True)
        self.assertTrue(harness.playAction.isEnabled())

    def test_videoKeepsPlayEnabled(self):
        harness = self.sync(loadedPath=support.media('movie.mkv'),
                            tracks=self.tracks, showingStill=False)
        self.assertTrue(harness.playAction.isEnabled())

    def test_emptyPanelDisablesTheShowButton(self):
        harness = self.sync(tracks=())
        self.assertFalse(harness.showAction.isEnabled())

    def test_tracksEnableTheShowButton(self):
        harness = self.sync(tracks=self.tracks)
        self.assertTrue(harness.showAction.isEnabled())

    def test_aRunningShowChecksTheButton(self):
        harness = self.sync(tracks=self.tracks, follow=True)
        self.assertTrue(harness.showAction.isChecked())
        self.assertTrue(harness.playlistPanel.btnShow.isChecked(), 'panel too')

    def test_noShowLeavesTheButtonUnchecked(self):
        harness = self.sync(tracks=self.tracks, follow=False)
        self.assertFalse(harness.showAction.isChecked())
        self.assertFalse(harness.playlistPanel.btnShow.isChecked(), 'panel too')


class DoubleClickHarness:
    """the real _onPlaylistPlay over recording stubs"""
    _onPlaylistPlay = MainFrame._onPlaylistPlay

    def __init__(self, tracks, dirty=False, pos=0):
        self.player = StubPlayer(tracks[pos] if tracks else None)
        self.player.isPlaylist = True
        self.player.filePath = None
        self.player.mpv.playlist_pos = pos
        self.playback = StubPlayback()
        self.playlistPanel = Playlist.PlaylistPanel()
        self.playlistPanel.addPaths(list(tracks))
        self._panelDirty = dirty
        self.asyncStarted = False

    def asyncPlay(self, func=None):
        self.asyncStarted = True


class DoubleClickTest(unittest.TestCase):
    """double-click is navigation: no transport is dictated, the loaded item
    decides. run=True is the slideshow button and dictates a run."""

    def setUp(self):
        support.app()
        self.tracks = [support.media('a.png'), support.media('movie.mkv')]

    def test_doubleClickIsPureNavigation(self):
        harness = DoubleClickHarness(self.tracks)
        harness._onPlaylistPlay(1)
        self.assertIsNone(harness.playback.initial, 'must not dictate transport')
        self.assertEqual(harness.player.jumped, 1)

    def test_showButtonDictatesARun(self):
        harness = DoubleClickHarness(self.tracks)
        harness._onPlaylistPlay(1, run=True)
        self.assertEqual(harness.playback.initial, (True, True))
        self.assertEqual(harness.player.jumped, 1)

    def test_sameIndexAppliesTransportDirectly(self):
        """jumping to the current track fires no track event"""
        harness = DoubleClickHarness(self.tracks, pos=1)
        harness._onPlaylistPlay(1)
        self.assertEqual(harness.playback.loadedCalls, 1)

    def test_dirtyPanelReloadsTheList(self):
        harness = DoubleClickHarness(self.tracks, dirty=True)
        harness._onPlaylistPlay(0)
        self.assertTrue(harness.asyncStarted)
        self.assertIsNone(harness.player.jumped)

    def test_emptyPanelDoesNothing(self):
        harness = DoubleClickHarness([])
        harness._onPlaylistPlay(0)
        self.assertIsNone(harness.player.jumped)
        self.assertFalse(harness.asyncStarted)


if __name__ == '__main__':
    unittest.main()
