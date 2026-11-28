// The big "Ask" button and the last question/answer.
// One tap: vibrate → listen → vibrate → send question → speak the answer.
// Works whether or not the camera is streaming (streaming uses no microphone).
// The VoiceService is shared with the warnings (stream_screen.dart), so answers and
// warnings go through the same speech queue and never talk over each other.
import 'package:flutter/services.dart' show HapticFeedback;
import 'package:material_ui/material_ui.dart';

import 'assistant_client.dart';
import 'languages.dart';
import 'main.dart' show kAccent;
import 'settings.dart';
import 'voice_service.dart';

enum AskState { idle, waiting, listening, thinking, speaking }

class AskPanel extends StatefulWidget {
  const AskPanel({super.key, required this.voice, this.info});

  final VoiceService voice;
  // Small status lines from the main screen, shown under the answer in the scroll area.
  final Widget? info;

  @override
  State<AskPanel> createState() => AskPanelState();
}

// Public, so the main screen can call ask() from the volume button or a tap anywhere
// (through a GlobalKey<AskPanelState>).
class AskPanelState extends State<AskPanel> {
  VoiceService get _voice => widget.voice;
  AskState _state = AskState.idle;
  String _question = '';
  String _answer = '';
  AppLanguage _language = english;

  // Same as pressing the Ask button: start a question, or stop listening / speaking.
  void ask() {
    if (_state == AskState.thinking || _state == AskState.waiting) return; // button is disabled then
    _onPressed();
  }

  Future<void> _onPressed() async {
    // A second tap stops listening early / stops speaking.
    if (_state == AskState.listening) return _voice.stopListening();
    if (_state == AskState.speaking) return _voice.stopSpeaking();
    if (_state != AskState.idle) return; // waiting / thinking: nothing to do

    // Read the latest settings (language, mock mode, IP).
    final settings = await SettingsStore.load();
    final lang = settings.language;
    setState(() {
      _language = lang;
      _question = '';
      _answer = '';
    });

    // 0) If a warning is being spoken, let it finish first
    //    (otherwise the microphone would hear the phone's own voice).
    _setState(AskState.waiting);
    await _voice.waitUntilSilent();

    // 1) Listen. Vibrate at the start and at the end.
    String question = '';
    _setState(AskState.listening);
    HapticFeedback.vibrate();
    try {
      question = await _voice.listen(lang);
    } catch (_) {
      // Speech recognition not available: question stays empty.
    }
    HapticFeedback.vibrate();

    if (question.isEmpty) {
      await _say(lang.didNotHear, lang);
      return;
    }
    setState(() => _question = question);
    if (!settings.mock && settings.serverIp.isEmpty) {
      await _say(lang.noServerIp, lang);
      return;
    }

    // 2) Ask (mock or real backend).
    _setState(AskState.thinking);
    String answer;
    try {
      final result = settings.mock
          ? await askMock(lang)
          : await askBackend(settings.serverIp, question, lang);
      answer = result.answer;
    } on AskException catch (e) {
      debugPrint('Ask failed: $e');
      answer = e.message(lang); // "Server not reachable…", "took too long…" or "had a problem…"
    } catch (e) {
      debugPrint('Ask failed: $e');
      answer = lang.serverError;
    }

    // 3) Speak the answer in the same language.
    await _say(answer, lang);
  }

  // Show and speak a sentence, then go back to idle.
  Future<void> _say(String text, AppLanguage lang) async {
    setState(() => _answer = text);
    _setState(AskState.speaking);
    await _voice.speak(text, lang);
    _setState(AskState.idle);
  }

  void _setState(AskState state) {
    if (mounted) setState(() => _state = state);
  }

  String get _buttonText => switch (_state) {
        AskState.idle => 'Ask',
        AskState.waiting => 'Wait…',
        AskState.listening => 'Listening… tap to stop',
        AskState.thinking => 'Thinking…',
        AskState.speaking => 'Speaking… tap to stop',
      };

  @override
  Widget build(BuildContext context) {
    // Arabic text is shown right-to-left.
    final direction = _language.isRtl ? TextDirection.rtl : TextDirection.ltr;
    const textStyle = TextStyle(fontSize: 22, color: Colors.white);
    const labelStyle = TextStyle(fontSize: 16, color: Colors.white70);

    // Layout: [scrollable question/answer + info] on top, big Ask button below.
    // The parent puts this panel in an Expanded, so a long answer scrolls inside
    // its own area instead of pushing the buttons or the camera preview off screen.
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Expanded(
          child: SingleChildScrollView(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                // Last question and answer (also useful for a sighted helper).
                // Labels are on their own line so they don't get mixed into Arabic text.
                if (_question.isNotEmpty) ...[
                  const Text('You asked', style: labelStyle),
                  Text(_question, style: textStyle, textDirection: direction),
                  const SizedBox(height: 8),
                ],
                if (_answer.isNotEmpty) ...[
                  const Text('Answer', style: labelStyle),
                  Text(_answer,
                      style: textStyle.copyWith(fontWeight: FontWeight.bold), textDirection: direction),
                  const SizedBox(height: 8),
                ],
                if (widget.info != null) widget.info!,
              ],
            ),
          ),
        ),
        const SizedBox(height: 12),

        // The big Ask button. TalkBack reads the label and the hint.
        Semantics(
          button: true,
          liveRegion: true, // TalkBack announces "Listening", "Thinking"...
          hint: 'Ask a question about what the camera sees',
          child: SizedBox(
            height: 100, // large target (at least 72 px)
            child: ElevatedButton(
              style: ElevatedButton.styleFrom(
                backgroundColor: _state == AskState.idle ? Colors.white : kAccent,
                foregroundColor: Colors.black,
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
              ),
              onPressed: (_state == AskState.thinking || _state == AskState.waiting) ? null : _onPressed,
              child: Text(
                _buttonText,
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 34, fontWeight: FontWeight.bold),
              ),
            ),
          ),
        ),
      ],
    );
  }
}
