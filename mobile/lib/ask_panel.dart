// The big "Ask" button and the last question/answer.
// One tap: vibrate → listen → vibrate → send question → speak the answer.
// Works whether or not the camera is streaming (streaming uses no microphone).
// The VoiceService is shared with the warnings (stream_screen.dart), so answers and
// warnings go through the same speech queue and never talk over each other.
import 'package:flutter/services.dart' show HapticFeedback;
import 'package:material_ui/material_ui.dart';

import 'assistant_client.dart';
import 'languages.dart';
import 'main.dart' show kAccent, kBackground;
import 'settings.dart';
import 'voice_service.dart';

enum AskState { idle, waiting, listening, thinking, speaking }

class AskPanel extends StatefulWidget {
  const AskPanel({
    super.key,
    required this.voice,
    this.info,
    this.leading,
    this.maxAnswerHeight = 200,
  });

  final VoiceService voice;
  // Small status lines from the main screen, shown under the answer in the scroll area.
  final Widget? info;
  // Shown left of the Ask button in the same row (the round Start/Stop button).
  final Widget? leading;
  // The question/answer area never grows taller than this: a long answer scrolls inside it.
  final double maxAnswerHeight;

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
    const labelStyle = TextStyle(fontSize: 16, color: Colors.white70);
    const questionStyle = TextStyle(fontSize: 18, color: Colors.white70);
    const answerStyle = TextStyle(fontSize: 22, fontWeight: FontWeight.bold, color: Colors.white);

    // Layout (inside the bottom sheet of the main screen):
    //   [question (small) + "Answer" + answer + info]  ← scrolls, at most maxAnswerHeight tall
    //   [leading (Start/Stop)] [  big yellow Ask pill  ]
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min, // only as tall as needed: the camera stays visible above
      children: [
        ConstrainedBox(
          constraints: BoxConstraints(maxHeight: widget.maxAnswerHeight),
          child: SingleChildScrollView(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                // Last question (smaller) and answer (also useful for a sighted helper).
                // Labels are on their own line so they don't get mixed into Arabic text.
                if (_question.isNotEmpty) ...[
                  const Text('You asked', style: labelStyle),
                  Text(_question, style: questionStyle, textDirection: direction),
                  const SizedBox(height: 8),
                ],
                const Text('Answer', style: labelStyle),
                if (_answer.isNotEmpty)
                  Text(_answer, style: answerStyle, textDirection: direction)
                else
                  const Text('Press Ask and say your question.', style: questionStyle),
                const SizedBox(height: 8),
                if (widget.info != null) widget.info!,
              ],
            ),
          ),
        ),
        const SizedBox(height: 12),

        Row(
          children: [
            if (widget.leading != null) ...[widget.leading!, const SizedBox(width: 12)],
            Expanded(child: _buildAskButton()),
          ],
        ),
      ],
    );
  }

  // The big yellow "Ask" pill (mic icon + text). TalkBack reads the label and the hint.
  Widget _buildAskButton() {
    final busy = _state == AskState.thinking || _state == AskState.waiting;
    return Semantics(
      button: true,
      liveRegion: true, // TalkBack announces "Listening", "Thinking"...
      hint: 'Ask a question about what the camera sees',
      child: SizedBox(
        height: 96, // large target (at least 72 px)
        child: ElevatedButton(
          style: ElevatedButton.styleFrom(
            // Yellow when ready; white while listening / speaking, so the change is visible.
            backgroundColor: _state == AskState.idle ? kAccent : Colors.white,
            foregroundColor: kBackground,
            // "Wait…" / "Thinking…": still readable (navy on light grey), not the faint default.
            disabledBackgroundColor: Colors.white70,
            disabledForegroundColor: kBackground,
            shape: const StadiumBorder(), // pill
            padding: const EdgeInsets.symmetric(horizontal: 16),
          ),
          onPressed: busy ? null : _onPressed,
          child: Row(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              // Decoration only: the text already says what the button does.
              Icon(_state == AskState.listening ? Icons.mic : Icons.mic_none, size: 34),
              const SizedBox(width: 8),
              Flexible(
                child: Text(
                  _buttonText,
                  textAlign: TextAlign.center,
                  maxLines: 2,
                  style: TextStyle(
                    // "Ask" big; the longer texts ("Listening… tap to stop") a bit smaller to fit.
                    fontSize: _state == AskState.idle ? 34 : 22,
                    fontWeight: FontWeight.bold,
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
