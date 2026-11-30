// Entry point of the app: sets the high-contrast theme and opens the stream screen.
import 'package:material_ui/material_ui.dart';

import 'stream_screen.dart';

// Colours shared by all screens. Dark navy background, yellow accent, white text.
// Contrast against the navy background (WCAG AA needs 4.5:1 for text):
//   white ≈ 16:1, yellow ≈ 11:1, green ≈ 9:1, orange ≈ 7:1  → all pass AA.
// Buttons and the warning banner use black / navy text on yellow, white or orange (≥ 7:1).
const Color kBackground = Color(0xFF0B1D3A); // dark navy
const Color kSurface = Color(0xFF13284D); // panel: slightly lighter navy (cards, text fields)
const Color kAccent = Color(0xFFFFD400); // yellow
const Color kOk = Color(0xFF3DDC84); // green  → "Live"
const Color kWarn = Color(0xFFFF8A3D); // orange → "Error" and warnings

void main() {
  runApp(const VoiceAssistantApp());
}

class VoiceAssistantApp extends StatelessWidget {
  const VoiceAssistantApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Voice Assistant With Eyes',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: kBackground,
        colorScheme: const ColorScheme.dark(
          primary: kAccent,
          onPrimary: Colors.black,
          secondary: kAccent,
          onSecondary: Colors.black,
          surface: kBackground,
          onSurface: Colors.white,
          surfaceContainerHighest: kSurface,
          error: kWarn,
          onError: Colors.black,
        ),
        appBarTheme: const AppBarTheme(
          backgroundColor: kBackground,
          foregroundColor: kAccent,
          titleTextStyle: TextStyle(color: kAccent, fontSize: 24, fontWeight: FontWeight.bold),
        ),
        // Big yellow buttons with black text by default (Settings "Save" button).
        elevatedButtonTheme: ElevatedButtonThemeData(
          style: ElevatedButton.styleFrom(
            backgroundColor: kAccent,
            foregroundColor: Colors.black,
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
          ),
        ),
        // Switches: yellow when ON, clearly visible when OFF.
        switchTheme: SwitchThemeData(
          thumbColor: WidgetStateProperty.resolveWith(
            (states) => states.contains(WidgetState.selected) ? Colors.black : Colors.white,
          ),
          trackColor: WidgetStateProperty.resolveWith(
            (states) => states.contains(WidgetState.selected) ? kAccent : kSurface,
          ),
          trackOutlineColor: const WidgetStatePropertyAll(Colors.white70),
        ),
      ),
      home: const StreamScreen(),
    );
  }
}
