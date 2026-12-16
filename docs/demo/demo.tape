# Records the replay of a captured session (docs/demo/replay.py) with vhs.
# Run docs/demo/build.sh from the repository root: it records this tape, then adds the rendered
# page and writes docs/assets/demo.gif and docs/assets/demo.mp4.

Output docs/demo/raw.gif

Require python3

Set Shell "bash"
Set FontFamily "Menlo"
Set FontSize 18
Set LetterSpacing 0
Set LineHeight 1.15
Set Width 1200
Set Height 750
Set Padding 24
Set Framerate 20
Set TypingSpeed 0
Set CursorBlink false
Set Theme { "name": "lwds-neutral", "background": "#18181b", "foreground": "#e4e4e7", "cursor": "#18181b", "selection": "#3f3f46", "black": "#18181b", "red": "#f87171", "green": "#4ade80", "yellow": "#fde047", "blue": "#60a5fa", "magenta": "#c084fc", "cyan": "#22d3ee", "white": "#e4e4e7", "brightBlack": "#71717a", "brightRed": "#fca5a5", "brightGreen": "#86efac", "brightYellow": "#fef08a", "brightBlue": "#93c5fd", "brightMagenta": "#d8b4fe", "brightCyan": "#67e8f9", "brightWhite": "#fafafa" }

# Start the replay off camera; it clears the screen and outlives the recording, so no shell prompt
# shows up again before the last frame.
Hide
Type "python3 docs/demo/replay.py --final-hold 30"
Enter
Sleep 300ms
Show

Sleep 46s
