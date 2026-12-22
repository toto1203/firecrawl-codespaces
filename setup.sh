#!/usr/bin/env bash
set -euo pipefail

FIRECRAWL_DIR="/workspaces/firecrawl"
FIRECRAWL_PORT=3663
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Pinned Firecrawl release. The commit is checked after checkout, so a tag that
# is moved upstream stops the setup instead of running unreviewed code.
# Upgrade together with the image digests in docker-compose.override.yaml.
FIRECRAWL_REPO="https://github.com/firecrawl/firecrawl.git"
FIRECRAWL_TAG="v2.11.987"
FIRECRAWL_COMMIT="16d94e5b2d984ff905b1bc32662c96d380799db0"

echo ""
echo "=== Firecrawl Codespace Setup ==="
echo ""

# --- Step 1: Clone Firecrawl at the pinned release ---
if [ ! -d "$FIRECRAWL_DIR/.git" ]; then
    echo "[1/4] Cloning Firecrawl ${FIRECRAWL_TAG}..."
    git clone --depth 1 --branch "$FIRECRAWL_TAG" "$FIRECRAWL_REPO" "$FIRECRAWL_DIR"
elif [ "$(git -C "$FIRECRAWL_DIR" rev-parse HEAD)" != "$FIRECRAWL_COMMIT" ]; then
    echo "[1/4] Switching existing clone to Firecrawl ${FIRECRAWL_TAG}..."
    git -C "$FIRECRAWL_DIR" fetch --depth 1 "$FIRECRAWL_REPO" "refs/tags/${FIRECRAWL_TAG}"
    git -C "$FIRECRAWL_DIR" checkout --quiet --detach FETCH_HEAD
else
    echo "[1/4] Firecrawl ${FIRECRAWL_TAG} already cloned — skipping."
fi

ACTUAL_COMMIT="$(git -C "$FIRECRAWL_DIR" rev-parse HEAD)"
if [ "$ACTUAL_COMMIT" != "$FIRECRAWL_COMMIT" ]; then
    echo "ERROR: Firecrawl ${FIRECRAWL_TAG} is at ${ACTUAL_COMMIT}," >&2
    echo "       expected ${FIRECRAWL_COMMIT}. Not starting." >&2
    exit 1
fi

cd "$FIRECRAWL_DIR"

# --- Step 2: Create .env ---
# BULL_AUTH_KEY is deliberately left unset: that keeps Firecrawl's admin routes
# and queue UI switched off, which is the upstream default.
if [ ! -f .env ]; then
    echo "[2/4] Creating .env (port ${FIRECRAWL_PORT}, no API keys)..."
    cat > .env << EOF
PORT=${FIRECRAWL_PORT}
HOST=0.0.0.0
USE_DB_AUTHENTICATION=false
EOF
else
    echo "[2/4] .env already exists — keeping it."
    if grep -q '^BULL_AUTH_KEY=' .env; then
        echo "      Removing BULL_AUTH_KEY left by an earlier setup (admin routes stay off)."
        sed -i '/^BULL_AUTH_KEY=/d' .env
    fi
fi

# --- Step 3: Copy docker-compose.override.yaml (pinned pre-built images) ---
# Always overwrite — ensures updates to the pinned images propagate on re-run.
if [ ! -f "$SCRIPT_DIR/docker-compose.override.yaml" ]; then
    echo "ERROR: docker-compose.override.yaml is missing next to setup.sh." >&2
    echo "       It pins the images and keeps the API on loopback. Not starting." >&2
    exit 1
fi
echo "[3/4] Copying docker-compose.override.yaml (pinned images)..."
cp "$SCRIPT_DIR/docker-compose.override.yaml" .

# --- Step 4: Start Firecrawl ---
echo "[4/4] Starting Firecrawl..."

# A failed pull is not fatal: on resume the images are already local, and a
# registry hiccup should not keep Firecrawl down. "--pull never" then starts
# only from local images, so a missing image stops the setup instead of being
# replaced by something else. Nothing is built from source.
docker compose pull || echo "  Could not refresh images — starting from the local copies."
docker compose up -d --pull never

# --- Health check ---
echo ""
echo "Waiting for Firecrawl to be ready..."

READY=false
for i in $(seq 1 60); do
    if curl -sf "http://localhost:${FIRECRAWL_PORT}/health/liveness" > /dev/null 2>&1; then
        READY=true
        break
    fi
    sleep 2
done

echo ""
if [ "$READY" = true ]; then
    echo "Firecrawl is running at http://localhost:${FIRECRAWL_PORT}"
    echo ""
    echo "=== Next: Connect from your local machine ==="
    echo ""
    echo "  1. Find your Codespace name:"
    echo "     gh codespace list"
    echo ""
    echo "  2. Forward the port to localhost:"
    echo "     gh codespace ports forward ${FIRECRAWL_PORT}:${FIRECRAWL_PORT} -c <codespace-name>"
    echo ""
    echo "  3. Firecrawl is now at http://localhost:${FIRECRAWL_PORT} on your machine."
    echo "     Add this to your CLAUDE.md to use it with Claude Code."
    echo ""
    echo "  Find emails and phone numbers on agency sites (needs python3):"
    echo "     python3 ${SCRIPT_DIR}/find_contacts.py https://www.example-agence.fr"
    echo ""
else
    echo "Firecrawl didn't respond within 2 minutes."
    echo "The services may still be starting — check logs:"
    echo "  cd ${FIRECRAWL_DIR} && docker compose logs"
    echo ""
fi
