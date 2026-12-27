#!/bin/sh
# Fetch upstream files on the installation host. Verify all six before using any.
set -eu
mkdir -p models
fetch() {
    curl --proto '=https' --proto-redir '=https' --fail --location --retry 4 --output "models/$1" "$2"
}
fetch met-medium.onnx https://huggingface.co/metrika-labs/FaceDetector-medium/resolve/c5daea0ecaa32d8234011081983b379c7d7a17dd/model.onnx
intel=https://storage.openvinotoolkit.org/repositories/open_model_zoo/2023.0/models_bin/1
for ext in bin xml; do
    fetch "point.$ext" "$intel/landmarks-regression-retail-0009/FP16/landmarks-regression-retail-0009.$ext"
    fetch "retail.$ext" "$intel/face-reidentification-retail-0095/FP16/face-reidentification-retail-0095.$ext"
done
fetch liveness.onnx https://raw.githubusercontent.com/facenox/face-antispoof-onnx/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/models/best_model_quantized.onnx
