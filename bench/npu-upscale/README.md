# Lumi on-device upscaling benchmark

This Android benchmark runs locally; models, video clips and result data are not
uploaded by the app. Model preparation, Gradle dependency resolution and the
optional Qualcomm service require network access. No model weights are included
in this repository. Only use models and images you are licensed to use.

## Build and run

Use JDK 17, Android SDK 34 and a connected device running Android 12 (API 31)
or later. From this directory:

```sh
./gradlew :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n com.lumi.npubench/.MainActivity
```

The package is `com.lumi.npubench`, activity `.MainActivity`. To request an
automatic run of all models:

```sh
adb shell am start -n com.lumi.npubench/.MainActivity --ez autoRun true --es model all
```

The UI can use a video selected through Android's file picker or generate
60-second and 300-second inputs. It attempts AVC and HEVC runs for each
selected model, and a 10-minute sustained AVC run with the first available
selected model. Codec availability varies by device. Missing models are
recorded as failed runs rather than benchmarked as successes.

Install the app and launch it once before copying models. The app reads its
external-files directory, normally
`/sdcard/Android/data/com.lumi.npubench/files/models/` for the primary user.
Paths can differ for other Android users or storage volumes. For example:

```sh
adb shell mkdir -p /sdcard/Android/data/com.lumi.npubench/files/models
adb push prepared/realesr-general-x4v3-fp16.onnx /sdcard/Android/data/com.lumi.npubench/files/models/
adb push prepared/realesr-general-x4v3-int8.onnx /sdcard/Android/data/com.lumi.npubench/files/models/
# Only after obtaining and verifying compatible ONNX files:
adb push prepared/quicksrnet-small.onnx /sdcard/Android/data/com.lumi.npubench/files/models/
adb push prepared/quicksrnet-medium.onnx /sdcard/Android/data/com.lumi.npubench/files/models/
```

The app does not download missing models or substitute synthetic outputs.
Missing or incompatible model files cannot produce a successful benchmark.
Results are published as JSON and CSV in public
`Downloads/lumi-npu-bench/` (e.g. `adb pull /sdcard/Download/lumi-npu-bench`).
These files may contain device identifiers and benchmark telemetry; treat them
as shareable public files. Deleting the app can remove its external model files;
keep your original models elsewhere.

## Real-ESRGAN general x4v3

The script implements upstream
[SRVGGNetCompact](https://github.com/xinntao/Real-ESRGAN/blob/master/realesrgan/archs/srvgg_arch.py):
3 input/output channels, 64 features, **32** body convolutions, PReLU,
pixel shuffle x4, and nearest-neighbor residual. This is not the larger RRDB
RealESRGAN_x4plus or the anime model. It loads the official general checkpoint
strictly and verifies its SHA-256. It exports the standard checkpoint only
(equivalent to denoise strength 1); upstream's default 0.5 blends a second
weak-denoise checkpoint, which this script does not implement.

Example on a Linux x86-64 host with Python 3.12. The PyTorch CPU wheel index
avoids downloading CUDA; other platforms should use the appropriate official
PyTorch wheel. The pinned versions are a practical starting point, not a
guarantee that the resulting model runs on every Android provider.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install 'torch==2.10.0' --index-url https://download.pytorch.org/whl/cpu
python -m pip install 'onnx==1.21.0' 'onnxruntime==1.23.2' \
  'onnxconverter-common==1.16.0' 'numpy==2.2.6' 'Pillow==13.0.0'
curl -fL -o realesr-general-x4v3.pth \
  https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth
echo '8dc7edb9ac80ccdc30c3a5dca6616509367f05fbc184ad95b731f05bece96292  realesr-general-x4v3.pth' | sha256sum -c -
python scripts/prepare_realesrgan.py --weights realesr-general-x4v3.pth \
  --calibration-dir calibration-images --height 256 --width 256 --output-dir prepared
```

Supply a nonempty directory of representative **low-resolution** PNG/JPEG,
BMP or WebP images, ideally sampled from the actual source videos. Calibration
uses every image in sorted filename order, converts to RGB, resizes to the
specified size and normalizes to [0,1]; it does not generate training data.
Use many diverse images and evaluate visual accuracy on held-out video. Smaller
sample sizes are useful for smoke tests, not reliable accuracy claims.
The pinned host versions were smoke-tested on Python 3.12 with the official
checkpoint and a single synthetic calibration image; this checks conversion,
not calibration quality or phone compatibility.

The script creates an opset-17 FP32 intermediate with dynamic spatial axes,
an FP16-converted graph with **float32 input and output**, and a statically
calibrated QDQ graph with signed INT8 per-channel Conv weights and unsigned
8-bit activations. The latter is not an all-integer model: unsupported or
unselected operations remain floating point. Both have NCHW RGB inputs [0,1]
and x4 outputs; clamp output to [0,1] before converting to pixels. The
FP16 converter can leave selected operations in FP32. Quantization can degrade
quality, and QDQ/FP16 support, graph partitioning, dynamic dimensions and
device drivers vary substantially. Neither filename proves NPU execution,
speedup, nor compatibility with a specific runtime. Use trusted checkpoints
and calibration images only.

## QuickSRNet small and medium

Qualcomm's documented recipes are
[QuickSRNetSmall](https://github.com/quic/ai-hub-models/tree/main/src/qai_hub_models/models/quicksrnetsmall)
and [QuickSRNetMedium](https://github.com/quic/ai-hub-models/tree/main/src/qai_hub_models/models/quicksrnetmedium).
Their current source defaults to 4x and RGB float [0,1], with a 1x3x128x128
input specification. Qualcomm's export uses its hosted AI Hub Workbench and
requires an account and configured API token; **do not put tokens in this
repository or command history**. Follow the vendor's current setup instructions,
then, in an isolated Python environment:

```sh
python -m pip install qai-hub-models
qai-hub-models install quicksrnetsmall
qai-hub-models install quicksrnetmedium
qai-hub-models export quicksrnetsmall --help
qai-hub-models export quicksrnetmedium --help
qai-hub-models export quicksrnetsmall
qai-hub-models export quicksrnetmedium
```

Select an ONNX Runtime export using the options shown by the installed version;
the exact flags, downloadable artifact names, layout, precision, and whether
its graph executes on this app's providers have not been independently verified.
Do not assume the default export is ONNX, or rename a TFLite/QNN binary to
`.onnx`. Inspect and test the resulting models before copying them as
`quicksrnet-small.onnx` and `quicksrnet-medium.onnx`. The app expects one
NCHW RGB float/float16 input and output, equal integer x/y scale, and compatible
operator support. AI Hub's channel-reordering or compiled outputs may not meet
that contract. Availability and licensing are governed by Qualcomm.

## Interpreting results and backend limits

The benchmark runs each model/codec against QNN-HTP, NNAPI, GPU, then CPU,
recording each attempt separately. The sustained run stops at the first
successful backend in that order. NNAPI is device/driver dependent, and its
CPU fallback is disabled. GPU is explicitly unsupported because NNAPI cannot
identify a GPU provider separately. Failed provider attempts do not count as
successful inference. Unsupported operators, absent libraries, incompatible
shapes, and failed inference can prevent a run. Consult the reported backend
and errors rather than assuming acceleration. QNN success requires first-frame
ONNX Runtime profile evidence of HTP execution with no CPU partitions; this
still does not establish a performance advantage.

### QNN HTP native libraries

The app declares `com.microsoft.onnxruntime:onnxruntime-android-qnn:1.20.0`.
The ONNX Runtime AAR itself contains `libonnxruntime.so` and
`libonnxruntime4j_jni.so`, not the `libQnnHtp.so` or `libQnnSystem.so`
backend libraries.
Its published [POM](https://repo.maven.apache.org/maven2/com/microsoft/onnxruntime/onnxruntime-android-qnn/1.20.0/onnxruntime-android-qnn-1.20.0.pom)
declares `com.qualcomm.qti:qnn-runtime:2.27.0` transitively. **Do not assume
that a particular APK contains the QNN runtime**: check the dependency
resolution and APK. QNN HTP cannot work if the compatible backend libraries
are absent or not loadable. Even with them, the device must have compatible
Qualcomm HTP firmware/FastRPC support and the model must be supported.

```sh
./gradlew :app:dependencies --configuration debugRuntimeClasspath
unzip -l app/build/outputs/apk/debug/app-debug.apk | grep -E 'lib/arm64-v8a/libQnn(Htp|System)'
```

The Qualcomm 2.27.0 runtime AAR contains arm64 `libQnnHtp.so`,
`libQnnHtpPrepare.so`, `libQnnSystem.so`, and matching
`libQnnHtpV{68,69,73,75}Stub.so` and `...Skel.so` files. If the transitive
runtime is missing or deliberately excluded, provision the **same 2.27.0
release's** Android arm64 libraries in
`app/src/main/jniLibs/arm64-v8a/` before rebuilding, subject to Qualcomm's
license. For example, with the vendor's
[`qnn-runtime-2.27.0.aar`](https://repo.maven.apache.org/maven2/com/qualcomm/qti/qnn-runtime/2.27.0/qnn-runtime-2.27.0.aar):

```sh
mkdir -p app/src/main/jniLibs/arm64-v8a
unzip -j qnn-runtime-2.27.0.aar 'jni/arm64-v8a/libQnnHtp*.so' \
  'jni/arm64-v8a/libQnnSystem.so' -d app/src/main/jniLibs/arm64-v8a
./gradlew :app:assembleDebug
```

Do **not** copy these files alongside an already packaged transitive AAR:
duplicate native libraries may break the build. If manually provisioning,
exclude the transitive `com.qualcomm.qti:qnn-runtime` dependency first. In the
app's Kotlin Gradle dependencies block, the existing dependency can be
expressed as:

```kotlin
implementation("com.microsoft.onnxruntime:onnxruntime-android-qnn:1.20.0") {
    exclude(group = "com.qualcomm.qti", module = "qnn-runtime")
}
```

Verify the rebuilt APK as above. Do not mix unrelated QNN releases or HTP
stub/skeleton versions; other SoCs may require files or firmware not present in
this AAR. Actual DSP loading and graph execution remain device-dependent and
have not been established by the presence of files alone.

Throughput depends on model, tile size, input resolution, codec, thermals,
memory, device and driver. Upscaling 4x in each dimension produces 16 times as
many pixels; real-time performance and a sustained 60 fps are **not**
guaranteed. CPU is a useful correctness baseline but can be slow. Compare
the same inputs, warmup and conditions and examine errors and telemetry;
battery and thermal sensors may be unavailable or too coarse to interpret
short runs.
