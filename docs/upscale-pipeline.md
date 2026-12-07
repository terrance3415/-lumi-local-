# Self-hosted video upscale pipeline

This pipeline uses a GPU machine **you own and control**. Lumi queues the work
locally and transfers the video over SSH to that machine; it does not provision
a GPU, use a hosted inference service, or require a cloud API key. The video
does leave the Lumi machine, so use a trusted network and SSH host-key
verification. Keep private keys and credentials out of the repository and
`.env.example`.

## What it does

One queue job represents a film built from its ordered input clips. The worker
splits them into keyframe chunks without re-encoding on the phone, transfers
them to your GPU machine, runs Real-ESRGAN on decoded frames, assembles the
result with the source audio, and transfers the finished film back. After
checksum verification and local publication, the remote final result is
deleted; removal of the remaining remote intermediate files is optional.
Work and checkpoint metadata are retained to support retries and restarts.
On failure, remote files may remain for diagnosis or retry.

## Requirements

- On the Termux phone: Python and the normal Lumi installation, plus `ffmpeg`
  and `ffprobe` (Termux ffmpeg 8.1 is already installed in the target setup),
  `rsync`, an SSH client and Tailscale. Ensure the source, work directory and
  delivery directory have enough free space. On Android grant Termux shared
  storage access with `termux-setup-storage` if delivering there.
- On the GPU machine: Python 3, `ffmpeg` with `libx264`, `ffprobe`, `rsync`,
  `sha256sum`, a working Vulkan GPU driver, Tailscale, and
  `realesrgan-ncnn-vulkan` with its model files.
  Use a GPU machine you control, for example an RTX 3060-class PC. The
  CPU-only Grok Bot cloud box with ephemeral storage is not a GPU worker.
  Verify the executable and model work on your machine before submitting a
  long film.
- Configure SSH key authentication and verify the host key independently.
  The Lumi worker must be able to connect non-interactively to the configured
  account. The account must have write access to its dedicated remote work
  directory. Use the GPU host's Tailscale address or name and an existing SSH
  service reachable through Tailscale, without opening new public inbound
  ports. `UPSCALE_KEY` is a path to the phone's private key, never the key
  contents. Do not commit the key, a password, or a real `.env`.

Check `tailscale status` on both machines and choose the GPU machine's
tailnet address or name for `UPSCALE_HOST`. Confirm its SSH host-key
fingerprint out of band and add the verified key to the phone's `known_hosts`;
strict host-key checking is enabled. Confirm a non-interactive connection with
the configured key and account before running a job. The dispatcher does not
validate that the configured host is on your tailnet; choosing a private,
trusted route is your responsibility. SSH and rsync use a 15-second
connection timeout and 15-second keepalives with three missed responses
allowed. Delivery does not overwrite an existing
output. Where atomic no-replace rename is unsupported, the worker falls back
to a resumable copy into an exclusively reserved destination; that destination
can appear before the copy is complete, so wait for the job to report done.

## Configuration

Copy `.env.example` to `.env` if needed and configure the optional upscale
settings. Environment variables already present in the process take precedence
over `.env`.

| Variable | Meaning |
| --- | --- |
| `UPSCALE_HOST` | Required Tailscale SSH hostname or IPv4 address for your own GPU machine; IPv6 literals are not accepted. |
| `UPSCALE_USER` | Optional SSH account on that machine; alternatively put `user@` in `UPSCALE_HOST`, not both. |
| `UPSCALE_PORT` | SSH port; default `22`. |
| `UPSCALE_KEY` | Optional path to the phone's SSH private key, not its contents; if unset, SSH uses its normal authentication configuration. |
| `UPSCALE_REMOTE_DIR` | Required absolute path to a dedicated work directory on that machine; only letters, digits, `_`, `-`, `.`, and `/` are accepted, and `.` and `..` path components are rejected. |
| `UPSCALE_MODEL_DIR` | Absolute path to Real-ESRGAN NCNN model files on the GPU host; default `/opt/realesrgan/models`. Uses the same path restrictions as `UPSCALE_REMOTE_DIR`. |
| `LUMI_UPSCALE_WORK_DIR` | Local intermediate files; default `~/lumi-upscale-work`. |
| `UPSCALE_DELIVER_DIR` | Local finished videos; default `/storage/emulated/0/Download/master-fnk-import`. Set a writable path appropriate for your device. |
| `LUMI_UPSCALE_CHUNK_SECONDS` | Target chunk length in seconds; default `30`. Cuts occur at keyframes. |
| `LUMI_UPSCALE_SCALE` | Upscale factor `2`, `3`, or `4`; default `4`. |
| `LUMI_UPSCALE_MODEL` | Real-ESRGAN model name; default `realesrgan-x4plus`. |
| `LUMI_UPSCALE_COMMAND_TIMEOUT` | Timeout for other commands, including `ffprobe`, in seconds; default `300`. |
| `LUMI_UPSCALE_TRANSFER_TIMEOUT` | Rsync timeout in seconds; default `21600`. |
| `LUMI_UPSCALE_CHUNK_TIMEOUT` | Local splitting and remote per-chunk processing timeout in seconds; default `21600`. |
| `LUMI_UPSCALE_ASSEMBLE_TIMEOUT` | Remote assembly timeout in seconds; default `21600`. |
| `LUMI_UPSCALE_REMOTE_CLEANUP` | Set to `1`, `true`, or `yes` to attempt deletion of the remaining remote job directory after verified delivery; default `false` (retain it). The remote final result is deleted regardless of this setting. |

Timeouts must be positive seconds. Adjust them for longer films or slower
hosts. Install the NCNN model files on the GPU host in `UPSCALE_MODEL_DIR`, which is
passed to the upscaler as `-m`. The default `realesrgan-x4plus`,
`realesrgan-x4plus-anime`, and `realesrnet-x4plus` require scale `4`;
`realesr-animevideov3` supports `2`, `3`, and `4`. For a custom model, select
a supported `2`, `3`, or `4` scale yourself. Upscaling increases pixel
dimensions; it cannot recover details that were not present in the source.

Clips in a film must have identical dimensions and frame rates. Each video
must have a constant, positive frame rate, usable frame timestamps, audio and
video stream start times within 0.002 seconds of zero, and a first video frame
timestamp within 0.002 seconds of zero. Inputs outside these limits are
rejected. Only the first video and first audio stream are used; subtitles
and other streams are not preserved. Real-ESRGAN output is encoded as H.264
with `libx264` on the GPU host. By default, separately upscaled chunks are
joined in order without another video re-encode. Matching AAC, MP3, AC3,
EAC3 or ALAC audio is copied. Other codecs, mismatched audio formats, or
missing audio in some clips are normalized to stereo 48 kHz AAC, with silence
for missing tracks.

## Queue and monitor

Start Lumi as usual and open the local UI. Select **Jobs**, enter a video file
or folder path (one path per line), and queue the job. The ordered clips form
one film; a folder contributes its immediate video files in sorted order, not
nested folders. Supported extensions are MP4, MKV, MOV, AVI, WebM and M4V.
Directory entries are sorted case-insensitively; repeated paths remain repeated
clips in the output.
The UI displays each film's status and progress and
provides pause, resume, cancel and retry actions. Pausing or cancelling a
running film requests a stop; resuming applies to paused films and retry
applies to failed films. The queue is stored in Lumi's existing SQLite
database, and abandoned work can be recovered after restart. Failures are
retried up to `LUMI_WORKER_MAX_ATTEMPTS` (default `3`) with exponential
backoff starting at 5 seconds and capped at 300 seconds.
Unchanged inputs and settings can resume using existing chunks after checksum
verification. Changing the inputs, scale, chunk length, model, model directory,
remote root or blend setting starts a new work directory; older directories are not
automatically removed. After each chunk checkpoint, the worker can process at
most one waiting local task before continuing the film.

Command timeouts stop the local process group and retain checkpoints for
retry. A watchdog also requests shutdown of the remote child when SSH
disconnects. A local `film-<film-id>.lock` under the work root and a
`.gpu-worker.lock` inside the remote job directory prevent overlapping
attempts while previous processes are still exiting. Do not remove live lock
files: if a remote orphan holds its lock, inspect the GPU host and stop only
the confirmed orphan before retrying. Lock contention follows the normal
retry and backoff policy.

For subprocess failures, the UI/API reports a safe program name and exit
status or timeout. Bounded stderr diagnostics go to the worker's stderr,
normally local `logs/worker.log`. The log may contain file paths or other
sensitive details; protect it and review and redact it before sharing.

For automation, the local API accepts `POST /api/upscale/jobs` with JSON such
as `{"paths": ["/path/to/film.mkv"], "blend": false}`. List with
`GET /api/upscale/jobs`, inspect with `GET /api/upscale/jobs/{id}`, and
`POST /api/upscale/jobs/{id}/{pause|resume|cancel|retry}` with an empty JSON
object for a control action. Paths refer to files on the Lumi machine.

### Optional blend

Select **Blend** when queueing a film, or set `"blend": true` in the API
request, to crossfade between separate clips. This uses a one-second video
`xfade` and audio `acrossfade` at each clip boundary and re-encodes the
assembled result. Each clip must be longer than one second. Blend is off by
default and does not apply to chunk boundaries inside a clip. Audio is
normalized to AAC, with generated silence when a clip has no audio.

## Throughput and usage estimates

Every quantity in this table is an **illustrative estimate**, not a benchmark,
guarantee, invoice, or quote. Actual results vary with input frame rate, model,
scale, GPU, connection, encoding, retries, and other workloads.

| Item | Estimate and assumptions |
| --- | --- |
| Example backlog | **Estimate:** 6,000 clips × 30 seconds × 50 MB each ≈ 300 GB of input; at an assumed 24 fps, 6,000 × 30 × 24 ≈ 4.32 million frames. |
| CPU-only Grok Bot box | **Estimate:** 2–10 weeks on its roughly 8 Xeon cores, with roughly 113 GB free and ephemeral disk. Not viable; do not send the backlog there. |
| User-owned RTX 3060-class PC | **Estimate:** at a sustained 10 fps, 4.32 million ÷ 10 = 432,000 seconds ≈ 5 days of continuous frame processing, excluding setup, transfer and other work. |
| Tailscale DERP relay | **Estimate:** 5–25 Mbps, and an illustrative 3–8 days total for upload plus download; this is not guaranteed or derived from sending the full 300 GB in *each* direction. Actual input and result sizes, compressed output, and routing matter. |
| Electricity | **Estimate:** 250 W for 5 days = 0.25 kW × 120 h = 30 kWh. At an illustrative Los Angeles rate of $0.30/kWh, 30 × $0.30 = $9; roughly $9–$10 depending on the actual rate. Other costs are excluded. |
| Phone work | **Estimate:** stream-copy chunking is relatively cheap in CPU and battery compared with re-encoding; actual use depends on the device and storage. |

**Transfer arithmetic estimate:** a full 300 GB in one direction at a
sustained 5–25 Mbps takes `300 × 8,000 / 25 = 96,000` to
`300 × 8,000 / 5 = 480,000` seconds, or roughly **1.1–5.6 days per
direction**, before overhead. If the full 300 GB is transferred in each
direction, this is roughly **2.2–11.1 days total**. The worker also transfers
the original clips for audio as well as the video chunks, so actual upload
volume can exceed the source size; results may have a different size. A direct
Tailscale connection may be faster than DERP, but neither a direct route nor a
particular throughput is guaranteed.

The pipeline itself has no hosted inference charge and requires no rented
GPU. The owner pays for their own hardware, electricity, storage and network
service; use measured power and actual tariffs for planning.

### Copilot implementation billing

This implementation is one GitHub Copilot coding-agent session. GitHub's
current billing, effective June 1, 2026, measures usage in GitHub AI Credits:
one credit equals $0.01 USD, and usage depends on the model and input, output
and cached tokens. A long frontier-model session spanning multiple files
generally uses more credits than a short chat; steering comments also consume
credits. Coding agents also use GitHub Actions minutes. Consult GitHub's
[individual billing documentation](https://docs.github.com/en/copilot/concepts/billing-and-usage/individuals/billing)
and [coding-agent documentation](https://docs.github.com/en/copilot/concepts/agent-capabilities/about-agents/about-third-party-coding-agents)
for current terms and your plan's usage.

**Legacy exception:** eligible Copilot Pro or Pro+ annual subscribers still on
request-based billing after June 1, 2026 are billed one premium request per
cloud-agent session, multiplied by the model rate, plus one premium request
times that rate for each steering comment. See
[legacy request-based billing](https://docs.github.com/en/copilot/reference/copilot-billing/request-based-billing-legacy/copilot-requests).
No session-specific credit or dollar total is estimated here.

## Storage and cleanup

The source is not the output and should be kept until the returned video has
been verified and reviewed. Allow space for source chunks, decoded frames,
encoded chunks, and the final video. Frame files on the GPU host can be much
larger than the compressed source. After verifying and publishing the local
output, the worker deletes the remote `result.mp4` before marking the film
done. If that deletion fails, the job retries; recovery verifies the published
file again and retries the remote deletion.

The rest of the remote work is retained by default. When remote cleanup is
enabled, the worker also attempts to remove the job's remote work directory
after delivery. Failure to remove that directory is ignored and does not fail
the job, so check it yourself. A previously published output recognized
during recovery can be returned without attempting that optional directory
cleanup. Failures, pauses and cancellations can leave work and partial files.

Once you no longer need retries, inspect the job returned by
`GET /api/upscale/jobs/{id}`: the current paths are under
`films[0].metadata.upscale_pipeline.local_work` and `remote_work`. Remove those
specific directories with a local file manager or shell and, for the remote
path, your normal SSH client. The delivery directory may also contain a hidden
`.film-<film-id>-<token>.partial.mp4` from an interrupted transfer or a
successful fallback copy; remove it only after checking it is no longer
needed. A fallback-copy destination can be incomplete after interruption;
keep it if resuming the job, and verify the job's status and output before
removing anything. Changed inputs or settings create
new work directories and replace the recorded paths, so older `film-<film-id>-<token>`
directories may need to be identified and removed separately under the local
work root and remote root. Check the job and directory names carefully; never
remove the source, finished output, root directories, other jobs' files, or
work that is active or still needed for a retry.
