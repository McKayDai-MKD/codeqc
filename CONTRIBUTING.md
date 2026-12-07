# 参与贡献

先看 [`docs/CAPABILITY-GAPS.md`](docs/CAPABILITY-GAPS.md) —— 那里列了所有已知缺陷和没做的部分。
挑一个你能帮上忙的，比从零想一个新功能有用。

---

## 最需要帮助的三件事

### 1. 真实样张（最有价值）

`examples/` 里现在只有 1 张图，远远不够。

**特别需要：**
- **模糊**的喷码（轻微失焦、运动拖影）
- **断笔**的喷码（点阵缺墨）
- **虚印**的喷码（压力不足、颜色浅）
- **非纸质材料**上的喷码（金属、塑料、玻璃、曲面）

这些是「清晰度判定」模块（现在没做）的前提 ——
没有多档模糊度的样本，就定不出「多模糊算不合格」的阈值。

**提交方式**：开一个 Issue，说清拍摄条件（什么材料、什么光、距离多少），
附上去掉品牌信息的图。

### 2. PLC 对接经验

现在只做了 Modbus TCP。需要：

| 协议 | 常见品牌 |
|---|---|
| 西门子 S7 | S7-1200 / S7-1500 |
| 三菱 MC | FX5U / Q 系列 |
| 欧姆龙 FINS | CJ / NJ 系列 |

如果你在真实产线上接过其中一种，把遇到的坑写在 Issue 里就行，不用写代码。

### 3. 其他板型移植

现在只在 x86 + Ubuntu 上验证过。需要：

- **RK3588**（需要 RKNN 推理后端）
- **Jetson**（需要 TensorRT）
- **树莓派**（性能可能不够，但值得试）

移植指南见 [`docs/PORTING.md`](docs/PORTING.md)。

---

## 代码贡献流程

```bash
git clone https://github.com/McKayDai-MKD/codeqc.git
cd codeqc
pip install -e ".[full]"

# 改代码
# ...

# 必须做的两件事
python -m compileall -q src/   # 语法检查
bash runall.sh                 # 全部测试
```

**提交前请确保测试全绿。** 现在有 455 项，任何一项红了都不要提 PR。

### 提交信息

不用很讲究，但要说清三件事：改了哪个模块、为什么改、怎么验证的。

```
ocr: 修复 det_limit_side_len 小于 320 时的崩溃

现象：传 256 时 Paddle 内部报 shape 错误
原因：检测网络要求输入边长是 32 的倍数且不小于 320
改法：在 validate() 里把下限卡死到 320，并在 help 里说明

验证：新增 tests/test_ocr.py::test_limit_too_small
```

---

## 代码风格

- **注释写「为什么」，不写「是什么」**
- **每个参数必须有中文 `label` 和 `help`**
  这是界面自动生成表单的依据，也是新手能不能自己调参的关键。
- **错误信息要说人话并给出办法**
  ```
  ✗ 不好：ValueError: invalid param
  ✓ 好：  "核大小必须是奇数，收到 4（偶数窗口没有中心点）"
  ```
- **不确定的地方写 TODO，不要假装能工作**
  GigE 后端就是明确报「未实现，需要厂商 SDK」，比留个空函数强。

---

## 新增一个能力单元

1. 在 `src/codeqc/capabilities/` 建文件，继承 `BaseCapability`
2. 实现 `schema()`，每个参数都要 `label` + `help`
3. 实现 `run(inputs, params, ctx)` 返回 dict
4. 在 `src/codeqc/engine/executor.py` 的 `REGISTRY` 里注册
5. 写测试（至少覆盖：正常路径、参数校验、异常输入）
6. 在 `docs/ARCHITECTURE.md` 补一行

**不需要写界面代码** —— 参数表单会自动生成。

---

## 许可证

提交代码即表示你同意以 [Apache-2.0](LICENSE) 授权。
