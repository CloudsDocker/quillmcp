# Source this from the repo root to get an isolated shell for recording the demo:
#   source docs/demo/sandbox.sh
# It never touches your real home folder, gh logins or MCP client configs.

REAL_UV="$(command -v uv)" || { echo "uv is required"; return 1; }
# Keep uv's real caches so the sandbox does not re-download Python.
export UV_CACHE_DIR="${UV_CACHE_DIR:-$("$REAL_UV" cache dir)}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$("$REAL_UV" python dir)}"

DEMO_ROOT=/tmp/quillmcp-demo
rm -rf "$DEMO_ROOT"
export HOME="$DEMO_ROOT/home"
mkdir -p "$HOME/.cursor"                     # makes setup detect Cursor
export QUILLMCP_HOME="$HOME/.quillmcp"
export PATH="$PWD/docs/demo/stub:$(dirname "$REAL_UV"):/usr/bin:/bin"
export PS1='$ '

# Download dependencies up front (outside the recording).
uvx quillmcp-ai warmup github_assistant >/dev/null 2>&1
clear
echo "SANDBOX READY"
