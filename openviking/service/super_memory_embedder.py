# SPDX-License-Identifier: AGPL-3.0
"""Optional CPU inference for local multilingual E5 models."""

import asyncio
import hashlib
import json
import logging
import os
import re
import struct
import unicodedata
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

logger = logging.getLogger(__name__)

DEFAULT_E5_MODEL = {
    "id": "e5-small-int8-614241f",
    "repository": "intfloat/multilingual-e5-small",
    "revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3",
    "license": "MIT",
    "dimensions": 384,
    "max_tokens": 512,
    "hosts": ("hf-mirror.com", "huggingface.co"),
    "files": {
        "model.onnx": {
            "path": "onnx/model_qint8_avx512_vnni.onnx",
            "size": 118346824,
            "sha256": "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88",
        },
        "tokenizer.json": {
            "path": "tokenizer.json",
            "size": 17082730,
            "sha256": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
        },
    },
}

_VOCAB_HEADER = struct.Struct("<7I")
_VOCAB_MAGIC = 827742786
_NORMALIZE_CHARS = {
    **dict.fromkeys((*range(1, 9), 11, *range(14, 32), 127, 143, 159)),
    **dict.fromkeys(
        (
            9,
            10,
            12,
            13,
            160,
            5760,
            *range(8192, 8208),
            8232,
            8233,
            8239,
            8287,
            9601,
            12288,
            65279,
            65533,
        ),
        " ",
    ),
}


class VocabularyBinTokenizer:
    def __init__(self, path: Path):
        data = path.read_bytes()
        if len(data) < _VOCAB_HEADER.size:
            raise ValueError("Truncated vocabulary.bin header")
        magic, size, self.unk_id, self.bos_id, self.eos_id, self.pad_id, pieces_size = (
            _VOCAB_HEADER.unpack_from(data)
        )
        if magic != _VOCAB_MAGIC:
            raise ValueError("Invalid vocabulary.bin magic")
        scores_end = _VOCAB_HEADER.size + 4 * size
        last_special_id = max(self.unk_id, self.bos_id, self.eos_id, self.pad_id)
        if size <= last_special_id or scores_end + 4 > len(data):
            raise ValueError("Invalid vocabulary.bin scores or token IDs")
        (filtered_count,) = struct.unpack_from("<I", data, scores_end)
        pieces_start = scores_end + 4 + 4 * filtered_count
        if pieces_start + pieces_size != len(data):
            raise ValueError("Invalid vocabulary.bin length")

        self._scores = struct.unpack_from(f"<{size}f", data, _VOCAB_HEADER.size)
        self._unk_score = min(self._scores) - 10.0
        filtered = set(struct.unpack_from(f"<{filtered_count}I", data, scores_end + 4))
        pieces = data[pieces_start:].decode("utf-8").split("\x00")
        if len(pieces) != size or max(filtered, default=0) >= size:
            raise ValueError("Invalid vocabulary.bin pieces or filtered IDs")
        self._piece_ids = {piece: i for i, piece in enumerate(pieces) if i not in filtered}
        self._max_piece_length = max(map(len, self._piece_ids), default=0)

    def encode(self, text: str) -> list[int]:
        text = text.translate(_NORMALIZE_CHARS)
        text = "～".join(unicodedata.normalize("NFKC", part) for part in text.split("～"))
        text = re.sub(r" {2,}", " ", text).replace(" ", "▁")
        if not text.startswith("▁"):
            text = "▁" + text

        best = [0.0] + [float("-inf")] * len(text)
        previous = [(0, self.unk_id)] * (len(text) + 1)
        for start in range(len(text)):
            score = best[start] + self._unk_score
            if score > best[start + 1]:
                best[start + 1] = score
                previous[start + 1] = (start, self.unk_id)
            for end in range(start + 1, min(len(text), start + self._max_piece_length) + 1):
                token = self._piece_ids.get(text[start:end])
                if token is not None:
                    score = best[start] + self._scores[token]
                    if score > best[end]:
                        best[end] = score
                        previous[end] = (start, token)

        tokens = []
        end = len(text)
        while end:
            end, token = previous[end]
            if token != self.unk_id or not tokens or tokens[-1] != self.unk_id:
                tokens.append(token)
        tokens.reverse()
        return [self.bos_id, *tokens[: DEFAULT_E5_MODEL["max_tokens"] - 2], self.eos_id]


def _has_model(path: Path) -> bool:
    return (path / "model.onnx").is_file() and any(
        (path / name).is_file() for name in ("tokenizer.json", "vocabulary.bin")
    )


def find_local_e5_model(data_dir: Path | None = None) -> Path | None:
    model_id = DEFAULT_E5_MODEL["id"]
    if data_dir is not None:
        local = data_dir / "models" / model_id
        if _has_model(local):
            return local
    cached = Path.home() / ".breezell" / "models" / model_id
    return cached if _has_model(cached) else None


def _matches_file(path: Path, size: int, sha256: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == sha256


def download_local_e5_model(target_dir: Path) -> Path:
    model = DEFAULT_E5_MODEL
    metadata = {key: model[key] for key in ("id", "repository", "revision", "license")}
    ready = target_dir / "ready.json"
    pending = {
        name: asset
        for name, asset in model["files"].items()
        if not _matches_file(target_dir / name, asset["size"], asset["sha256"])
    }
    if not pending:
        with suppress(OSError, ValueError):
            current = json.loads(ready.read_text(encoding="utf-8"))
            if isinstance(current, dict) and all(current.get(k) == v for k, v in metadata.items()):
                return target_dir

    target_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target_dir) as temporary:
        staging = Path(temporary)
        for name, asset in pending.items():
            part = staging / f"{name}.part"
            for host in model["hosts"]:
                url = f"https://{host}/{model['repository']}/resolve/{model['revision']}/{asset['path']}"
                try:
                    with urlopen(url, timeout=60) as source, part.open("wb") as output:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            if output.tell() + len(chunk) > asset["size"]:
                                raise ValueError("Download exceeds expected size")
                            output.write(chunk)
                    if not _matches_file(part, asset["size"], asset["sha256"]):
                        raise ValueError("Download size or SHA-256 mismatch")
                    break
                except (OSError, HTTPException, ValueError) as exc:
                    logger.warning("Could not download %s from %s (%s)", name, host, exc)
            else:
                raise RuntimeError(f"Could not download and verify {name} from Hugging Face")
            part.replace(target_dir / name)
        ready_part = staging / "ready.json.part"
        ready_part.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        ready_part.replace(ready)
    return target_dir


class LocalOnnxEmbedder:
    def __init__(self, model_dir: Path):
        import numpy as np
        import onnxruntime as ort

        tokenizer_file = model_dir / "tokenizer.json"
        if tokenizer_file.is_file():
            from tokenizers import Tokenizer

            tokenizer = Tokenizer.from_file(str(tokenizer_file))
            tokenizer.enable_truncation(max_length=DEFAULT_E5_MODEL["max_tokens"])
            tokenizer.no_padding()
            self._encode = tokenizer.encode
        else:
            self._encode = VocabularyBinTokenizer(model_dir / "vocabulary.bin").encode

        self.model_id = model_dir.name
        ready = model_dir / "ready.json"
        with suppress(OSError, ValueError):
            metadata = json.loads(ready.read_text(encoding="utf-8"))
            if isinstance(metadata, dict) and isinstance(metadata.get("id"), str):
                self.model_id = metadata["id"] or self.model_id
        self._np = np
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2) // 2))
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        options.enable_mem_pattern = False
        self._session = ort.InferenceSession(
            str(model_dir / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self._inputs = self._session.get_inputs()
        outputs = [output.name for output in self._session.get_outputs()]
        self._output = "last_hidden_state" if "last_hidden_state" in outputs else outputs[0]

    def _embed(self, text: str, is_query: bool) -> list[float]:
        np = self._np
        encoding = self._encode(("query: " if is_query else "passage: ") + text[:3000])
        if isinstance(encoding, list):
            ids, mask = encoding, [1] * len(encoding)
        else:
            ids, mask = encoding.ids, encoding.attention_mask
        values = {"input_ids": ids, "attention_mask": mask, "token_type_ids": [0] * len(ids)}
        inputs = {
            item.name: np.asarray(
                [values[item.name]], dtype=np.int32 if item.type == "tensor(int32)" else np.int64
            )
            for item in self._inputs
        }
        hidden = self._session.run([self._output], inputs)[0][0]
        weights = np.asarray(mask)[:, None]
        pooled = (hidden * weights).sum(axis=0) / max(1, sum(mask))
        norm = np.linalg.norm(pooled)
        return (pooled / norm).tolist() if norm and np.isfinite(norm) else []

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return await asyncio.to_thread(self._embed, text, is_query)


def load_local_embedder(model_dir: str | Path) -> LocalOnnxEmbedder | None:
    if not model_dir:
        return None
    try:
        path = Path(model_dir).expanduser().resolve()
        if _has_model(path):
            return LocalOnnxEmbedder(path)
    except Exception as exc:
        logger.warning("Could not load local Super Memory embedding model (%s)", type(exc).__name__)
    return None
