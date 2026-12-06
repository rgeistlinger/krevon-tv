# code-repo.sh — sourced by the Server/ build scripts: sets REPO, the
# server code checkout the Mac server app is built from.
#
#   1. KREVON_CODE_REPO, when set;
#   2. else the path in Server/code-repo.local (one line; not tracked, so
#      each machine names its own checkout);
#   3. else the folder two up from Server/, when it is the server's code
#      (the public repository keeps this Mac code inside it).
# Stops with a message when none of them is a server checkout.
_code_repo_here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -n "${KREVON_CODE_REPO:-}" ]; then
    REPO="$KREVON_CODE_REPO"
elif [ -s "$_code_repo_here/code-repo.local" ]; then
    REPO="$(head -n 1 "$_code_repo_here/code-repo.local")"
    REPO="${REPO/#\~/$HOME}"
else
    REPO="$_code_repo_here/../.."
fi
if [ ! -f "$REPO/headless_server.py" ]; then
    echo "The server's code was not found at $REPO." >&2
    echo "Set KREVON_CODE_REPO to the server checkout, or put its path in" >&2
    echo "$_code_repo_here/code-repo.local" >&2
    exit 1
fi
REPO="$(cd "$REPO" && pwd)"
