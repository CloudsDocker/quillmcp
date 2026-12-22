# Renders docs/demo/demo.gif. From the repo root:
#   brew install vhs        # also installs ttyd and ffmpeg
#   vhs docs/demo/demo.tape
# Everything runs in a sandbox (see sandbox.sh), so no real accounts or paths appear.

Require uv

Output docs/demo/demo.gif

Set Shell "bash"
Set FontSize 20
Set Width 1200
Set Height 720
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 45ms

Hide
Type "source docs/demo/sandbox.sh" Enter
Wait+Screen@300s /SANDBOX READY/
Type "clear" Enter
Show

Type "# one command to set up. it finds your gh login and asks for almost nothing"
Enter
Sleep 1.5s
Type "uvx quillmcp-ai setup"
Sleep 600ms
Enter

Wait+Screen@60s /Set up github_assistant/
Sleep 1.5s
Enter
Wait+Screen@30s /Add Jira/
Sleep 1.2s
Enter
Wait+Screen@30s /Add a calendar/
Sleep 1.2s
Enter
Wait+Screen@120s /Which client/
Sleep 1.5s
Enter
Wait+Screen@30s /a backup is kept/
Sleep 1.5s
Enter
Wait+Screen@30s /Restart/
Sleep 3s

Type "clear"
Enter
Type "cat ~/.cursor/mcp.json"
Sleep 600ms
Enter
Sleep 5s

Type "# restart your client, then ask: list my open pull requests"
Enter
Sleep 4s
