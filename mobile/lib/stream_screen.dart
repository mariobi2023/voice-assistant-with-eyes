// Main screen: status text, camera preview, the big Start / Stop button,
// the big Ask button (AskPanel) and the proactive warnings (WarningClient).
//
// Usable without looking at the screen:
//   - VOLUME UP = Ask (hardware_keys.dart + MainActivity.kt), while the app is open.
//   - TalkBack OFF: a tap ANYWHERE on the screen = Ask (except Settings and Start/Stop).
//     TalkBack ON: normal accessible buttons only, so TalkBack gestures keep working.
//   - Streaming starts by itself when the app opens (if a server IP is set), and the
//     result is spoken: "Streaming started" or why it failed.
//   - The first time, the app says "Press volume up to ask a question.".
import 'dart:async';

import 'package:flutter/services.dart' show HapticFeedback;
import 'package:flutter_webrtc/flutter_webrtc.dart';
import 'package:material_ui/material_ui.dart';

import 'ask_panel.dart';
import 'hardware_keys.dart';
import 'languages.dart';
import 'main.dart' show kAccent, kOk, kWarn;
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
  bool _showPreview = true; // "Show camera preview" in Settings

  // Share of the screen height used by the camera preview. Fixed, so it never
  // shrinks when the answer text is long (the answer scrolls instead).
  static const double _previewShare = 0.42;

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
    setState(() => _lastWarning = warning.text);
    unawaited(_voice.speak(warning.text, warning.language));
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
        WarningStatus.polling => 'Warnings: connected (checking every second)',
        WarningStatus.notOnServer => 'Warnings: not available on this server yet',
      };

  Color get _statusColor => switch (_status) {
        StreamStatus.live => kOk,
        StreamStatus.error => kWarn,
        _ => Colors.white,
      };

  @override
  Widget build(BuildContext context) {
    final streaming = _status == StreamStatus.connecting || _status == StreamStatus.live;
    // true when TalkBack (or another screen reader) is on.
    final talkBackOn = MediaQuery.of(context).accessibleNavigation;

    return Scaffold(
      appBar: AppBar(
        title: const Text('Voice Assistant'),
        actions: [
          IconButton(
            icon: const Icon(Icons.settings, size: 36),
            tooltip: 'Settings', // read aloud by TalkBack
            onPressed: streaming ? null : _openSettings,
          ),
        ],
      ),
      // SafeArea: keeps the Ask button above Android's navigation bar.
      body: SafeArea(
        // TalkBack OFF: a tap anywhere on the body = Ask. The Start/Stop and Ask buttons are
        // deeper in the tree, so they win their own taps. The Settings icon is in the app bar,
        // outside this area. TalkBack ON: no tap-anywhere (TalkBack uses taps to read things).
        child: GestureDetector(
          behavior: HitTestBehavior.opaque, // empty space reacts too
          excludeFromSemantics: true, // invisible to TalkBack
          onTap: talkBackOn ? null : _askHandsFree,
          child: Padding(
            padding: const EdgeInsets.all(16),
            // LayoutBuilder gives the real height available, to size the preview from it.
            child: LayoutBuilder(
              builder: (context, constraints) => Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  ..._buildStatus(),
                  const SizedBox(height: 12),

                  // Camera preview: fixed height, portrait 3:4 (only if ON in Settings).
                  if (_showPreview) ...[
                    SizedBox(
                      height: constraints.maxHeight * _previewShare,
                      child: _buildPreview(),
                    ),
                    const SizedBox(height: 12),
                  ],

                  _buildStartStopButton(streaming),
                  const SizedBox(height: 12),

                  // Takes all the space left: answer (scrolls if long) + Ask button at the bottom.
                  Expanded(
                    child: AskPanel(key: _askKey, voice: _voice, info: _buildInfo(talkBackOn)),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  // Big status line ("Live", "Error: …") and the last warning, always visible.
  List<Widget> _buildStatus() => [
        // liveRegion: TalkBack announces the status every time it changes.
        Semantics(
          liveRegion: true,
          child: Text(
            _statusText,
            textAlign: TextAlign.center,
            maxLines: 2, // a long error never pushes the rest down (TalkBack still reads it all)
            overflow: TextOverflow.ellipsis,
            style: TextStyle(fontSize: 30, fontWeight: FontWeight.bold, color: _statusColor),
          ),
        ),
        // Last warning on screen for a sighted helper. Not a liveRegion:
        // TalkBack would read it too, on top of our own voice.
        if (_lastWarning.isNotEmpty)
          Text(
            _lastWarning,
            textAlign: TextAlign.center,
            maxLines: 2,
            overflow: TextOverflow.ellipsis,
            style: const TextStyle(fontSize: 22, fontWeight: FontWeight.bold, color: kWarn),
          ),
      ];

  // Portrait camera picture with rounded corners and a thin border.
  // AspectRatio 3:4 + "cover": the image fills the box without being stretched.
  Widget _buildPreview() {
    const radius = BorderRadius.all(Radius.circular(16));
    return ExcludeSemantics(
      child: Center(
        child: AspectRatio(
          aspectRatio: 3 / 4,
          child: Container(
            // foregroundDecoration: the border is drawn ON TOP of the video.
            foregroundDecoration: BoxDecoration(
              borderRadius: radius,
              border: Border.all(color: Colors.white54, width: 1.5),
            ),
            child: ClipRRect(
              borderRadius: radius,
              child: ColoredBox(
                color: Colors.black, // shown before the camera starts
                child: RTCVideoView(_preview, objectFit: RTCVideoViewObjectFit.RTCVideoViewObjectFitCover),
              ),
            ),
          ),
        ),
      ),
    );
  }

  // Smaller info lines, shown under the answer (they scroll with it).
  Widget _buildInfo(bool talkBackOn) {
    const infoStyle = TextStyle(fontSize: 18, color: Colors.white70);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          talkBackOn ? 'Volume up = Ask' : 'Volume up or tap anywhere = Ask',
          textAlign: TextAlign.center,
          style: const TextStyle(fontSize: 20, color: kAccent),
        ),
        Text(
          _serverIp.isEmpty ? 'No server IP set' : 'Server: $_serverIp',
          textAlign: TextAlign.center,
          style: infoStyle,
        ),
        Text(_warningsText, textAlign: TextAlign.center, style: infoStyle),
      ],
    );
  }

  // One big button: Start when idle, Stop when streaming.
  Widget _buildStartStopButton(bool streaming) => SizedBox(
        height: 80, // large target (at least 72 px)
        child: ElevatedButton(
          style: ElevatedButton.styleFrom(
            backgroundColor: streaming ? kWarn : kAccent,
            foregroundColor: Colors.black,
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
          ),
          // Disabled while connecting, so the user can't press twice.
          onPressed: _status == StreamStatus.connecting ? null : (streaming ? _stop : _start),
          child: Text(
            streaming ? 'Stop streaming' : 'Start streaming',
            style: const TextStyle(fontSize: 30, fontWeight: FontWeight.bold),
          ),
        ),
      );
}
