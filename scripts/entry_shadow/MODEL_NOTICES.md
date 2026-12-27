# Entry experiment model provenance

This inventory covers six files for the Metrika and Intel experiment, including the existing presentation attack detection (PAD) model. It records the publishers' terms and the exact files checked. The repository's MIT license applies separately from model licenses.

**Commercial distribution of the full Home Assistant image remains blocked.** The trial ZIP contains only the first five files below and their documentation. The diagnostic add-on also bundles Facenox for mandatory liveness. This inventory grants no door authorization and does not establish rights to process biometric data or footage.

From a trusted checkout of the same revision, run `python scripts/entry_shadow/model_pack.py --verify ARCHIVE.zip` in the trial environment. The offline check compares the exact file list, model hashes, license, attribution, this document and the complete manifest without extracting files. A zero exit code confirms trial ZIP integrity only. The commercial hold is reported separately. Rebuild older trial archives if their notices differ.

## Verified artifacts

Compare the contents of each model file before loading it. Renaming a file does not change the digest. Download only from the publisher locations below. No weights are embedded in this document.

| Local name | Publisher artifact | SHA-256 |
|---|---|---|
| `met-medium.onnx` | Metrika Labs FaceDetector-medium, `model.onnx` | `e889c2c549dd275d81243a82b505db3ed4240ec3f2f3b1eb46eb847dcf3c3bdd` |
| `point.xml` | Intel FP16 `landmarks-regression-retail-0009.xml` | `1d7e43d3060e8f0328932ae9eeced07ff216eac80f10fd07b58c52fbaf69af58` |
| `point.bin` | Intel FP16 `landmarks-regression-retail-0009.bin` | `a7285eec8cb20a50c0ed567c426db6c7b8753c51b47f798f8ef5d8e0fa12d3c5` |
| `retail.xml` | Intel FP16 `face-reidentification-retail-0095.xml` | `ce53d2c9c08c0bd1c1660fb8a5b6d0e3e4ec19eb92f1036d2d83a85e83082dce` |
| `retail.bin` | Intel FP16 `face-reidentification-retail-0095.bin` | `241229ca3d206321868d46ce74a3c0b06c49cea58db7dc70b2e842ff287545d1` |
| `liveness.onnx` | Facenox MiniFASNet V2 SE `models/best_model_quantized.onnx` | `fde20585635cae62ed1d41796f76b6f8bc4b92cd91ec1cf0f1bc6485d2d587a9` |

### Metrika Labs

Copyright 2026 Metrika Labs. [Apache License 2.0](https://huggingface.co/metrika-labs/FaceDetector-medium/blob/c5daea0ecaa32d8234011081983b379c7d7a17dd/LICENSE).

The [model card](https://huggingface.co/metrika-labs/FaceDetector-medium/blob/c5daea0ecaa32d8234011081983b379c7d7a17dd/README.md) describes independent training on Google Open Images with Metrika annotations. The local detector matches the [publisher's LFS SHA-256](https://huggingface.co/metrika-labs/FaceDetector-medium/blob/c5daea0ecaa32d8234011081983b379c7d7a17dd/model.onnx). SCRFD architecture attribution does not license any InsightFace model weights.

Preserve the [upstream NOTICE](https://huggingface.co/metrika-labs/FaceDetector-medium/blob/c5daea0ecaa32d8234011081983b379c7d7a17dd/NOTICE) with redistributions.

> Based on SCRFD (InsightFace) by Jia Guo, Jiankang Deng, Alexandros Lattas, and Stefanos Zafeiriou.
>
> Face detection training by Metrika Labs.
> Contributors: vladlinv

### Intel Open Model Zoo

Copyright (c) 2023-2024 Intel Corporation (model manifests). The [landmark model manifest](https://github.com/openvinotoolkit/open_model_zoo/blob/1b8ed573991e915937610b99dcc6cdfa4f68de6a/models/intel/landmarks-regression-retail-0009/model.yml) and [identity model manifest](https://github.com/openvinotoolkit/open_model_zoo/blob/1b8ed573991e915937610b99dcc6cdfa4f68de6a/models/intel/face-reidentification-retail-0095/model.yml) each point to the [Apache License 2.0](https://github.com/openvinotoolkit/open_model_zoo/blob/1b8ed573991e915937610b99dcc6cdfa4f68de6a/LICENSE). Both XML/BIN pairs match the published sizes and SHA-384 checksums for the **FP16** entries in Intel's 2023.0 artifact store. The two other precision variants have different checksums.

### Facenox and the open provenance question

Copyright 2025 John Raiven Olazo. The [repository license](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/LICENSE) is Apache 2.0. The [pinned README](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/README.md) lists the quantized model and credits Minivision AI's Silent Face Anti-Spoofing architecture. The local PAD file matches the add-on's Dockerfile digest and the [upstream file](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/models/best_model_quantized.onnx) with Git blob ID `a729f76bdeda49d8022b08c039f089b71029d1d7`.

The authors report [testing on CelebA-Spoof](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/docs/METRICS.md). Their [training configuration](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/src/minifasv2/config.py#L25-L49) reads `metas/labels/train_label.json` and their [loader](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/src/minifasv2/data.py#L189-L215) reads spoof type at index 40. Both match the [CelebA-Spoof data layout](https://github.com/ZhangYuanhan-AI/CelebA-Spoof). The [dataset agreement](https://github.com/ZhangYuanhan-AI/CelebA-Spoof#dataset-agreement) restricts commercial use of its images and derived data. Neither a benchmark nor compatible training code proves which data trained this checkpoint or whether the restriction applies to its weights. The [dynamic quantization script](https://github.com/facenox/face-antispoof-onnx/blob/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad/scripts/quantize_onnx.py#L81-L98) does not identify the training data.

Before commercial release, obtain confirmation of the training and fine-tuning data rights and commercial redistribution rights for the identified PAD checkpoint, or select a PAD model with documented rights and revalidate it. Preserve the existing liveness requirement and fail closed if PAD is unavailable. Include screen replays and varied face crops in testing given the [maintainer's reported limitations](https://github.com/facenox/face-antispoof-onnx/issues/15#issuecomment-6182364250).

## Home Assistant 8.0.1

The public source tree contains model identifiers, checksums, attribution and licenses. The add-on build fetches the six pinned files directly from their publishers and checks them against licenses/manifest.sha256. The private offline packager verifies operator-provided files separately. Never commit an assembled private package or an installation's data.

The HA image uses a separate 256-dimensional gallery. Its private door variant requires an audited migration, mandatory PAD and exclusive operation. The diagnostic variant has no access output. Both use the same unmodified model files. InsightFace supplies MIT-licensed decoder code only. No Buffalo weights are included. The build removes unused example photos and mean-shape data, includes third-party notices and records Python and Debian package inventories. Commercial clearance of the assembled image remains pending, including the PAD checkpoint and final dependency review.

## Release checks

- Include a full copy of the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0.txt) with redistributed artifacts. Preserve applicable notices, include the Metrika attribution above and clearly label any changed files. Links alone do not supply the license text.
- Exclude all Buffalo weights, their download or fallback paths, and cached Buffalo embeddings from the candidate. Regenerate any reference vectors from authorized source images in a separate gallery. [InsightFace's licensing terms](https://www.insightface.ai/solutions/face-recognition-licensing) distinguish its MIT software from its separately licensed model packages.
- If distributing the SCRFD decoder or Face class from [InsightFace 2.1](https://pypi.org/project/insightface/2.1/), retain the applicable MIT copyright and permission notice. The official wheel also bundles sample images and a mean-shape data file. Omit unused data assets from a commercial image or verify their separate terms before including them.
- Audit the final package and its other assets separately. Keep a record of publisher versions, permissions, notices and artifact hashes for each release.
