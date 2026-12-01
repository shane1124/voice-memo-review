# 第三方开源组件与离线模型许可声明（THIRD_PARTY_NOTICES）

`voice-memo-review` 本身以 MIT 许可证发布（见同目录 `LICENSE`）。macOS Apple Silicon 离线免编译分发包内随附以下第三方开源可执行组件与离线声纹分离模型，特此按各自许可证条款完整披露版权归属、上游版本、修改声明、学术引用与许可证全文。

---

## 1. FluidAudio（`bin/fluidaudiocli`）

- **上游仓库**：https://github.com/FluidInference/FluidAudio
- **锁定版本与提交**：`v0.15.5`（commit `19600a485baa4998812e4654b70d2bab8f2c9949`）
- **许可证**：Apache License 2.0（完整许可证全文见 `licenses/FluidAudio-Apache-2.0.txt`）
- **平台要求**：macOS 14.0+（`arm64` Apple Silicon）
- **Apache-2.0 第 4(b) 条修改说明**：
  离线包内的 `bin/fluidaudiocli` 由上述上游提交在干净构建目录启用 `-file-prefix-map` / `-ffile-prefix-map` 编译并剥离本地符号表生成；构建前仅对两处包含开发者路径或编译宏的源文件（`Sources/FluidAudioCLI/Commands/ASR/Parakeet/SlidingWindow/AsrBenchmark.swift` 与 `Sources/FluidAudioCLI/DatasetParsers/AMIKaldiData.swift`）做了相对路径字面量替换，未更改任何声纹推理与聚类逻辑。

### FluidAudio 内含子模块声明

1. **fastcluster（`FastClusterWrapper`）**
   - 版权所有：© 2011 Daniel Müllner；© Google Inc.
   - 许可证：BSD 2-Clause License（完整全文见 `licenses/fastcluster-LICENSE.md`）
2. **VBx 说话人聚类算法（Variational Bayes HMM clustering）**
   - 版权所有：Copyright 2021-2024 BUT Speech@FIT (original VBx project)
   - 许可证：Apache License 2.0（完整全文见 `licenses/vbx-LICENSE.md`）

---

## 2. 离线说话人分离 Core ML 模型（`models/speaker-diarization/`）

- **模型用途**：本地离线声纹特征提取、分割与说话人聚类（`FBank.mlmodelc`、`Segmentation.mlmodelc`、`Embedding.mlmodelc`、`PldaRho.mlmodelc` 编译产物及 `plda-parameters.json`、`xvector-transform.json` 参数）
- **许可证**：Creative Commons Attribution 4.0 International（**CC BY 4.0**）
  - 许可证链接：https://creativecommons.org/licenses/by/4.0/
  - 上游许可范围与声明文件（原样随附）：`licenses/speaker-diarization-NOTICE.md`（来源：`https://huggingface.co/FluidInference/speaker-diarization-coreml/blob/main/NOTICE.md`；本分发包仅收录其 Community-1 范围文件，不含旧版 legacy 工件）
- **四方完整署名与修改说明（Attribution & Modification Statement）**：
  本目录分发的模型文件为 **经修改的 Core ML 转换产物（modified Core ML conversions）**，按上游 CC BY 4.0 要求完整署名如下四方贡献者：
  1. **pyannote**：底层 Community-1 说话人分离流水线与分割/嵌入检查点发布方（`https://huggingface.co/pyannote/speaker-diarization-community-1`，参考不可变修订 `3533c8cf8e369892e6b79ff1bf80f7b0286a54ee`），以 CC BY 4.0 发布；
  2. **WeSpeaker**：说话人声纹嵌入（Speaker Embedding / VoxCeleb ResNet34-LM 架构与训练方法）研究与开源工具链归属方，以 CC BY 4.0 发布；
  3. **Brno University of Technology / BUT Speech@FIT**：PLDA 概率线性判别分析与 x-vector 变换参数（`plda.npz`、`xvec_transform.npz`，源自 `https://huggingface.co/BUT-FIT/diarizen-wavlm-large-s80-md/blob/6285693ddd5b38e8229acb93f864f3d04a82bee1/plda/LICENSE`）权利人，显式以 CC BY 4.0 授权（含商业用途）；
  4. **Fluid Inference**：将上述 PyTorch 组件修改并转换为面向 Apple 平台的 Core ML 编译包（引入固定与枚举输入张量尺寸、按模型元数据应用混合精度存储、将 FBank 前端与 Embedding 后端解耦，并编译为 `.mlmodelc`；参考转换仓库 `https://github.com/FluidInference/mobius@33fd6eab634966ae7db4d73da3376a90379642fb`，Hugging Face 快照 `1ed7a662fdc7109e36d822db793ee6eebdaf8594`）。本分发包未对上述 Core ML 模型权重做二次重训或修改，并随包原样保留 `models/speaker-diarization/provenance.json`（含上游关于原始转换历史可复现性边界的说明）。

### 上游要求保留的学术引用（Required Citations）

#### Speaker segmentation（pyannote）

```bibtex
@inproceedings{Plaquet23,
  author={Alexis Plaquet and Hervé Bredin},
  title={{Powerset multi-class cross entropy loss for neural speaker diarization}},
  year=2023,
  booktitle={Proc. INTERSPEECH 2023},
}
```

#### Speaker embedding（WeSpeaker）

```bibtex
@inproceedings{Wang2023,
  title={Wespeaker: A research and production oriented speaker embedding learning toolkit},
  author={Wang, Hongji and Liang, Chengdong and Wang, Shuai and Chen, Zhengyang and Zhang, Binbin and Xiang, Xu and Deng, Yanlei and Qian, Yanmin},
  booktitle={ICASSP 2023, IEEE International Conference on Acoustics, Speech and Signal Processing (ICASSP)},
  pages={1--5},
  year={2023},
  organization={IEEE}
}
```

#### Speaker clustering（BUT Speech@FIT / VBx）

```bibtex
@article{Landini2022,
  author={Landini, Federico and Profant, J{\'a}n and Diez, Mireia and Burget, Luk{\'a}{\v{s}}},
  title={{Bayesian HMM clustering of x-vector sequences (VBx) in speaker diarization: theory, implementation and analysis on standard tasks}},
  year={2022},
  journal={Computer Speech & Language},
}
```

### 随包分发的模型文件与 SHA-256 清单

| 相对路径（`models/speaker-diarization/` 下） | 字节大小 | SHA-256 |
| :--- | ---: | :--- |
| `Embedding.mlmodelc/analytics/coremldata.bin` | 243 | `8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682` |
| `Embedding.mlmodelc/coremldata.bin` | 704 | `4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004` |
| `Embedding.mlmodelc/metadata.json` | 2818 | `1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5` |
| `Embedding.mlmodelc/model.mil` | 78432 | `22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3` |
| `Embedding.mlmodelc/weights/weight.bin` | 13412288 | `99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b` |
| `FBank.mlmodelc/analytics/coremldata.bin` | 243 | `0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a` |
| `FBank.mlmodelc/coremldata.bin` | 853 | `57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759` |
| `FBank.mlmodelc/metadata.json` | 3409 | `2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a` |
| `FBank.mlmodelc/model.mil` | 15667 | `27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed` |
| `FBank.mlmodelc/weights/weight.bin` | 1776896 | `9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36` |
| `PldaRho.mlmodelc/analytics/coremldata.bin` | 243 | `8940ea6044dbcbefa22da8cc41e0b485e1fb5ed89aecaf37c6e0c483a97ddcd7` |
| `PldaRho.mlmodelc/coremldata.bin` | 763 | `4d9741477f721c79b09fcdfe455110c4b7d4272e2de3496bf1729d966d3ee418` |
| `PldaRho.mlmodelc/metadata.json` | 2749 | `b314cf25a93e46b4076883a6f5a2f8848b73c3851bd9d36074d067f35a1c7945` |
| `PldaRho.mlmodelc/model.mil` | 7613 | `83aee2e5310d19b5f202aea97d07a0e12102556d1b32ef3ed08b36f7f9725041` |
| `PldaRho.mlmodelc/weights/weight.bin` | 200192 | `80f7d229202636d372428c90596f11a91545f07da77259f07153aaf225914a36` |
| `Segmentation.mlmodelc/analytics/coremldata.bin` | 243 | `64265f8e7ad41a5f68d630c15288c2499cca5892ad49e20096819cdeac004cdb` |
| `Segmentation.mlmodelc/coremldata.bin` | 812 | `ea51481b8bd3e496ad3cf16f066ddaa37f20e8772eaac76b3393c28de20e06bc` |
| `Segmentation.mlmodelc/metadata.json` | 3410 | `88dbf0b07208fe142e1729c2b4c974ad3599fcb2ae5d5f18fce782b225384124` |
| `Segmentation.mlmodelc/model.mil` | 43063 | `d37e4ce30b406a6b34f765f769b9baed3178cc0c2b2e299c641daa43a052dd3f` |
| `Segmentation.mlmodelc/weights/weight.bin` | 5959360 | `c3189a64946c75bc24fcb98afe89ad78c52bdbadfdf65e857fb1b81e2cc9fbb2` |
| `config.json` | 2 | `44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a` |
| `plda-parameters.json` | 89416 | `38ee28d4269c076cef254ee760bbd811f0738a92e0f01f9699ad372828c5de8f` |
| `provenance.json` | 10048 | `0353430db062715c411ba32e66cb435b9caee2662bccdb298f9e5d1bae760872` |
| `xvector-transform.json` | 177499 | `f7cd5cc16e63e2d89db052a23018ecfc47a311998ed1e9e39838fbac65048688` |
