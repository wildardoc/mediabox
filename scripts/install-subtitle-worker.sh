#!/bin/bash
# Install the Whisper subtitle worker (scripts/subtitle_worker.py) as a system service.
#   sudo scripts/install-subtitle-worker.sh
# Builds scripts/.venv-whisper for this machine, installs
# mediabox-subtitle-worker.service, and lets the user restart it without a
# password. Re-run after pulling changes. See docs/subtitles.md.
#
# Which Whisper build:
#   NVIDIA GPU, compute capability >= 6  faster-whisper (CTranslate2 4) + CUDA 12 libraries
#   NVIDIA GPU, compute capability 5.x   faster-whisper 0.10.1 + CTranslate2 3.24 + CUDA 11
#                                        (CTranslate2 4 has no kernels for these cards,
#                                        e.g. mercury's GTX 745; float32 only)
#   no usable NVIDIA GPU                 faster-whisper on the CPU (media)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-robert}"
VENV="$SCRIPT_DIR/.venv-whisper"
UNIT=/etc/systemd/system/mediabox-subtitle-worker.service
SUDOERS=/etc/sudoers.d/mediabox-subtitle-worker

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi
as_user() { sudo -u "$RUN_USER" -H "$@"; }

cc=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1 | tr -d ' ' || true)
if [[ -n "$cc" && "${cc%%.*}" -ge 6 ]]; then
    flavor=cuda12
elif [[ -n "$cc" && "${cc%%.*}" -eq 5 ]]; then
    flavor=cuda11
else
    flavor=cpu
fi
echo "Whisper build: $flavor${cc:+ (GPU compute capability $cc)}"

[[ -x "$VENV/bin/python" ]] || as_user python3 -m venv "$VENV"
pip() { as_user "$VENV/bin/pip" install -q "$@"; }
pip --upgrade pip
pip plexapi requests numpy
case $flavor in
    cuda12) pip faster-whisper nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*" ;;
    cuda11) pip --no-deps "faster-whisper==0.10.1"
            pip "ctranslate2==3.24.0" av tokenizers "huggingface_hub<1" onnxruntime \
                nvidia-cublas-cu11 "nvidia-cudnn-cu11==8.*" ;;
    cpu)    pip faster-whisper ;;
esac

site=$("$VENV/bin/python" -c 'import site; print(site.getsitepackages()[0])')
ld=""
[[ -d "$site/nvidia/cublas/lib" ]] && ld="$site/nvidia/cublas/lib:$site/nvidia/cudnn/lib"
if [[ $flavor == cpu ]]; then
    nice="Nice=19
IOSchedulingClass=best-effort
IOSchedulingPriority=7"
    device=cpu
else
    nice="Nice=10"
    device=cuda
fi

cat > "$UNIT" <<EOF
[Unit]
Description=Mediabox Whisper subtitle worker (scripts/subtitle_worker.py)
After=network-online.target remote-fs.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$SCRIPT_DIR
Environment=PYTHONUNBUFFERED=1
Environment=SUBTITLE_DEVICE=$device
${ld:+Environment=LD_LIBRARY_PATH=$ld}
ExecStart=$VENV/bin/python $SCRIPT_DIR/subtitle_worker.py run
# systemctl reload: finish the current job, then load new code (reload.py)
ExecReload=/bin/kill -HUP \$MAINPID
Restart=on-failure
RestartSec=60
TimeoutStopSec=90
$nice

[Install]
WantedBy=multi-user.target
EOF

echo "$RUN_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart mediabox-subtitle-worker, /usr/bin/systemctl reload mediabox-subtitle-worker" > "$SUDOERS"
chmod 0440 "$SUDOERS"
visudo -cf "$SUDOERS" >/dev/null

systemctl daemon-reload
systemctl enable mediabox-subtitle-worker >/dev/null
# Running already: let it finish its job and reload (reload.py); else start it
if systemctl is-active --quiet mediabox-subtitle-worker; then
    systemctl reload mediabox-subtitle-worker && echo "Asked mediabox-subtitle-worker to reload after its current job"
else
    systemctl restart mediabox-subtitle-worker
fi
sleep 5
systemctl --no-pager --lines=0 status mediabox-subtitle-worker | sed -n '1,4p'
echo
echo "Log:   $SCRIPT_DIR/logs/subtitle-worker-$(hostname -s).log"
echo "Queue: $VENV/bin/python $SCRIPT_DIR/subtitle_worker.py status"
