// Main screen, "full-screen camera" layout:
//   - the camera preview fills the whole screen (navy background if the preview is OFF)
//   - top bar on top of it: status (dot + "Live"…) and the Settings gear
//   - orange warning banner under the top bar ("Door ahead.   3 s ago"), gone after 8 s
//   - bottom sheet: last question/answer + round Start/Stop button + big Ask pill
// The proactive warnings come from WarningClient; questions go through AskPanel.
//
// Usable without looking at the screen:
//   - VOLUME UP = Ask (hardware_keys.dart + MainActivity.kt), while the app is open.
//   - TalkBack OFF: a tap anywhere on the CAMERA AREA = Ask (not on the top bar or bottom sheet).
//     TalkBack ON: normal accessible buttons only, so TalkBack gestures keep working.
//   - Streaming starts by itself when the app opens (if a server IP is set), and the
//     result is spoken: "Streaming started" or why it failed.
//   - The first time, the app says "Press volume up to ask a question.".
import 'dart:async';

import 'package:flutter/services.dart' show HapticFeedback, SystemUiOverlayStyle;
import 'package:flutter_webrtc/flutter_webrtc.dart';
import 'package:material_ui/material_ui.dart';

import 'ask_panel.dart';
import 'hardware_keys.dart';
import 'languages.dart';
import 'main.dart' show kAccent, kBackground, kOk, kWarn;
import 'settings.dart';
import 'voice_service.dart';
import 'warning_client.dart';
import 'whip_client.dart';

// The four states the screen can be in.
enum StreamStatus { idle, connecting, live, error }

class StreamScreen extends StatefulWidget {
  const StreamScreen({super.key});

  @override
  State<StreamScreen> createState() => _StreamScreenState();
}

class _StreamScreenState extends State<StreamScreen> {
  final _whip = WhipClient();
  final _preview = RTCVideoRenderer(); // shows what the camera sends
  // One voice for the whole app: answers and warnings share its speech queue.
  final _voice = VoiceService();
  late final _warnings = WarningClient(
    onWarning: _onWarning,
    onStatusChanged: (status) {
      if (mounted) setState(() => _warningStatus = status);
    },
  );
  final _askKey = GlobalKey<AskPanelState>(); // to start a question from volume up / a tap
  StreamStatus _status = StreamStatus.idle;
  String _errorText = '';
  String _serverIp = '';
  AppLanguage _language = english; // for the sentences the app speaks
  bool _announceStart = false; // speak "Streaming started" / failed once per start
  WarningStatus _warningStatus = WarningStatus.off;
  String _lastWarning = '';
  DateTime? _warningAt; // when the last warning arrived (for "3 s ago")
  Timer? _warningTimer; // ticks every second while the banner is shown
  bool _showPreview = true; // "Show camera preview" in Settings

  // The banner disappears this long after the warning arrived.
  static const _bannerDuration = Duration(seconds: 8);

  @override
  void initState() {
    super.initState();
    _preview.initialize();
    HardwareKeys.listen(_askHandsFree); // volume up = Ask
    _startUp();

    // Update the status when the WebRTC connection really connects or drops.
    _whip.onConnectionState = (state) {
      if (!mounted) return;
      if (state == RTCPeerConnectionState.RTCPeerConnectionStateConnected) {
        setState(() => _status = StreamStatus.live);
        if (_announceStart) _say(_language.streamingStarted);
        _announceStart = false;
      } else if (state == RTCPeerConnectionState.RTCPeerConnectionStateFailed ||
          state == RTCPeerConnectionState.RTCPeerConnectionStateDisconnected) {
        // Was it already live (lost later) or still starting (could not start)?
        _say(_status == StreamStatus.live ? _language.streamingLost : _language.streamingFailed);
        _announceStart = false;
        _showError('Connection lost');
        _whip.stop();
        _preview.srcObject = null;
        _clearWarningBanner();
      }
    };
  }

  // When the app opens: settings -> first-time hint -> start streaming by itself.
  Future<void> _startUp() async {
    final settings = await _loadSettings();
    if (settings == null) return; // screen already closed
    if (await SettingsStore.isFirstHint()) _say(_language.volumeHint);
    if (settings.serverIp.isNotEmpty) {
      _start();
    } else if (!settings.mock) {
      _say(_language.noServerIp); // nothing will work without it: tell the user at once
    }
  }

  // Volume up (or a tap anywhere): same as pressing the Ask button.
  // Ignored while another page (Settings) is open on top of this one.
  void _askHandsFree() {
    if (!mounted || !(ModalRoute.of(context)?.isCurrent ?? true)) return;
    _askKey.currentState?.ask();
  }

  // Speak a short status sentence (goes through the same queue as answers and warnings).
  void _say(String text) => unawaited(_voice.speak(text, _language));

  @override
  void dispose() {
    _warningTimer?.cancel();
    HardwareKeys.stop();
    _warnings.stop();
    _voice.stopListening();
    _voice.stopSpeaking();
    _whip.stop();
    _preview.dispose();
    super.dispose();
  }

  // Read the settings and (re)start the warnings with them (server /events or /alerts, or mock timer).
  // Returns the settings, or null if the screen was closed meanwhile.
  Future<AppSettings?> _loadSettings() async {
    final settings = await SettingsStore.load();
    if (!mounted) return null;
    setState(() {
      _serverIp = settings.serverIp;
      _language = settings.language;
      _showPreview = settings.showPreview;
    });
    _warnings.start(settings);
    return settings;
  }

  // A warning arrived: vibrate strongly, show it, and speak it.
  // speak() puts it in the queue: if an answer is being spoken, the warning comes right after.
  void _onWarning(Warning warning) {
    _vibrateStrongly();
    _showWarningBanner(warning.text);
    unawaited(_voice.speak(warning.text, warning.language));
  }

  // Show the orange banner and refresh its "N s ago" every second; hide it after 8 s.
  void _showWarningBanner(String text) {
    _warningTimer?.cancel();
    setState(() {
      _lastWarning = text;
      _warningAt = DateTime.now();
    });
    _warningTimer = Timer.periodic(const Duration(seconds: 1), (_) {
      if (!mounted) return;
      if (DateTime.now().difference(_warningAt!) >= _bannerDuration) {
        _clearWarningBanner();
      } else {
        setState(() {}); // redraw "N s ago"
      }
    });
  }

  // Hide the banner (after 8 s, or when streaming stops).
  void _clearWarningBanner() {
    _warningTimer?.cancel();
    _warningTimer = null;
    if (mounted) setState(() => _lastWarning = '');
  }

  // Three vibrations in a row: different from the single buzz of the Ask button,
  // so the user feels at once that this is a warning.
  Future<void> _vibrateStrongly() async {
    for (var i = 0; i < 3; i++) {
      await HapticFeedback.vibrate();
      await Future.delayed(const Duration(milliseconds: 300));
    }
  }

  void _showError(String message) {
    setState(() {
      _status = StreamStatus.error;
      _errorText = message;
    });
  }

  Future<void> _start() async {
    if (_serverIp.isEmpty) {
      _showError('Set the server IP in Settings');
      _say(_language.noServerIp);
      return;
    }
    setState(() => _status = StreamStatus.connecting);
    _announceStart = true; // "Streaming started" is spoken when WebRTC is really connected
    try {
      final stream = await _whip.start(_serverIp);
      _preview.srcObject = stream;
      // Status becomes "Live" in onConnectionState when WebRTC is connected.
    } catch (e) {
      _announceStart = false;
      _showError(e.toString().replaceFirst('Exception: ', ''));
      _say(_language.streamingFailed);
    }
  }

  Future<void> _stop() async {
    _announceStart = false;
    await _whip.stop();
    _preview.srcObject = null;
    _clearWarningBanner();
    setState(() => _status = StreamStatus.idle);
  }

  Future<void> _openSettings() async {
    await Navigator.push(context, MaterialPageRoute(builder: (_) => const SettingsScreen()));
    _loadSettings(); // IP, language or mock mode may have changed: restart the warnings
  }

  // Text and colour for each status.
  String get _statusText => switch (_status) {
        StreamStatus.idle => 'Not streaming',
        StreamStatus.connecting => 'Connecting…',
        StreamStatus.live => 'Live',
        StreamStatus.error => 'Error: $_errorText',
      };

  String get _warningsText => switch (_warningStatus) {
        WarningStatus.off => 'Warnings: off (no server IP)',
        WarningStatus.mock => 'Warnings: mock (every 30 s)',
        WarningStatus.connecting => 'Warnings: server not reachable, retrying…',
        WarningStatus.connected => 'Warnings: connected',
        WarningStatus.polling => 'Warnings: connected (polling /alerts)',
        WarningStatus.notOnServer => 'Warnings: not available on this server yet',
      };

  Color get _statusColor => switch (_status) {
        StreamStatus.live => kOk,
        StreamStatus.error => kWarn,
        _ => Colors.white,
      };

  // Colour of the small dot next to the status.
  Color get _dotColor => switch (_status) {
        StreamStatus.live => kOk,
        StreamStatus.connecting => kAccent,
        StreamStatus.error => kWarn,
        StreamStatus.idle => Colors.white54,
      };

  @override
  Widget build(BuildContext context) {
    final streaming = _status == StreamStatus.connecting || _status == StreamStatus.live;
    // true when TalkBack (or another screen reader) is on.
    final talkBackOn = MediaQuery.of(context).accessibleNavigation;
    final screenHeight = MediaQuery.sizeOf(context).height;

    // Light status-bar icons (clock, battery) on our dark top bar.
    return AnnotatedRegion<SystemUiOverlayStyle>(
      value: SystemUiOverlayStyle.light,
      child: Scaffold(
        backgroundColor: kBackground, // seen when the preview is OFF or before the camera starts
        body: Stack(
          fit: StackFit.expand,
          children: [
            // 1) Camera area = the whole screen, behind everything.
            //    TalkBack OFF: a tap here = Ask. The top bar and the bottom sheet are drawn
            //    on top and catch their own taps, so they never trigger Ask by accident.
            //    TalkBack ON: no tap-anywhere (TalkBack uses taps to read things).
            GestureDetector(
              behavior: HitTestBehavior.opaque, // empty space reacts too
              excludeFromSemantics: true, // invisible to TalkBack
              onTap: talkBackOn ? null : _askHandsFree,
              child: _showPreview
                  // "cover": fills the screen, cropped at the edges, never stretched.
                  ? ExcludeSemantics(
                      child: RTCVideoView(_preview,
                          objectFit: RTCVideoViewObjectFit.RTCVideoViewObjectFitCover),
                    )
                  : const SizedBox.expand(), // plain navy (the Scaffold background)
            ),

            // 2) Top: status bar + warning banner.
            Positioned(
              top: 0,
              left: 0,
              right: 0,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  _buildTopBar(streaming),
                  if (_lastWarning.isNotEmpty) _buildWarningBanner(),
                ],
              ),
            ),

            // 3) Bottom sheet: answer + Start/Stop + Ask.
            Positioned(
              left: 0,
              right: 0,
              bottom: 0,
              child: _buildBottomSheet(streaming, talkBackOn, screenHeight),
            ),
          ],
        ),
      ),
    );
  }

  // Semi-transparent navy bar: status on the left, Settings gear on the right.
  // The colour goes behind the phone's status bar; SafeArea keeps the content below it.
  Widget _buildTopBar(bool streaming) {
    return ColoredBox(
      color: kBackground.withValues(alpha: 0.8),
      child: SafeArea(
        bottom: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(16, 4, 4, 4),
          child: Row(
            children: [
              ExcludeSemantics(
                child: Container(
                  width: 14,
                  height: 14,
                  decoration: BoxDecoration(color: _dotColor, shape: BoxShape.circle),
                ),
              ),
              const SizedBox(width: 10),
              Expanded(
                // liveRegion: TalkBack announces the status every time it changes.
                child: Semantics(
                  liveRegion: true,
                  child: Text(
                    _statusText,
                    maxLines: 2, // a long error never pushes the rest down (TalkBack still reads it all)
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(fontSize: 24, fontWeight: FontWeight.bold, color: _statusColor),
                  ),
                ),
              ),
              IconButton(
                icon: const Icon(Icons.settings, size: 32),
                color: kAccent,
                disabledColor: Colors.white38,
                tooltip: 'Settings', // read aloud by TalkBack
                constraints: const BoxConstraints(minWidth: 48, minHeight: 48), // at least 44 px
                onPressed: streaming ? null : _openSettings,
              ),
            ],
          ),
        ),
      ),
    );
  }

  // Orange banner with the last warning and its age. Not a liveRegion: the app already
  // speaks the warning, TalkBack would read it a second time on top of our voice.
  Widget _buildWarningBanner() {
    final seconds = DateTime.now().difference(_warningAt ?? DateTime.now()).inSeconds;
    const style = TextStyle(fontSize: 22, fontWeight: FontWeight.bold, color: kBackground);
    return ColoredBox(
      color: kWarn,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
        child: Row(
          children: [
            Expanded(
              child: Text(_lastWarning, maxLines: 2, overflow: TextOverflow.ellipsis, style: style),
            ),
            const SizedBox(width: 12),
            Text(seconds < 1 ? 'now' : '$seconds s ago', style: style.copyWith(fontSize: 18)),
          ],
        ),
      ),
    );
  }

  // Navy sheet with rounded top corners. SafeArea keeps the Ask button above Android's
  // navigation bar; the colour still goes down behind it.
  Widget _buildBottomSheet(bool streaming, bool talkBackOn, double screenHeight) {
    return Container(
      decoration: BoxDecoration(
        color: kBackground.withValues(alpha: 0.92),
        borderRadius: const BorderRadius.vertical(top: Radius.circular(24)),
      ),
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(16, 16, 16, 12),
          child: AskPanel(
            key: _askKey,
            voice: _voice,
            info: _buildInfo(talkBackOn),
            leading: _buildStartStopButton(streaming),
            // The answer scrolls inside this height, so the camera always stays visible.
            maxAnswerHeight: screenHeight * 0.25,
          ),
        ),
      ),
    );
  }

  // Smaller info lines, shown under the answer (they scroll with it).
  Widget _buildInfo(bool talkBackOn) {
    const infoStyle = TextStyle(fontSize: 16, color: Colors.white70);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          talkBackOn ? 'Volume up = Ask' : 'Volume up or tap the camera = Ask',
          style: const TextStyle(fontSize: 18, color: kAccent),
        ),
        Text(_serverIp.isEmpty ? 'No server IP set' : 'Server: $_serverIp', style: infoStyle),
        Text(_warningsText, style: infoStyle),
      ],
    );
  }

  // Round 72 px button: yellow with a play icon = Start, orange ring with a square = Stop.
  // The icon's semanticLabel is what TalkBack reads ("Start streaming, button").
  Widget _buildStartStopButton(bool streaming) {
    return SizedBox(
      width: 72,
      height: 72,
      child: ElevatedButton(
        style: ElevatedButton.styleFrom(
          shape: CircleBorder(
            side: streaming ? const BorderSide(color: kWarn, width: 4) : BorderSide.none,
          ),
          padding: EdgeInsets.zero,
          backgroundColor: streaming ? kBackground : kAccent,
          foregroundColor: streaming ? kWarn : kBackground,
          disabledBackgroundColor: kBackground,
          disabledForegroundColor: kWarn.withValues(alpha: 0.5),
        ),
        // Disabled while connecting, so the user can't press twice.
        onPressed: _status == StreamStatus.connecting ? null : (streaming ? _stop : _start),
        child: Icon(
          streaming ? Icons.stop_rounded : Icons.play_arrow_rounded,
          size: streaming ? 36 : 44,
          semanticLabel: streaming ? 'Stop streaming' : 'Start streaming',
        ),
      ),
    );
  }
}
