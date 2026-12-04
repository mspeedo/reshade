#pragma once
#include "reshade_api.hpp"
#include <cstdint>
#include <cstddef>
// Private diagnostic ABI, not a change to the public ReShade add-on API.
// 0: request statistics; 1: old query slot completed (ticks==nullptr if unavailable);
// 2: new slot submitted. Names and timestamps are valid only during the callback.
using X36ProfileCallback = bool (*)(reshade::api::effect_runtime *, reshade::api::effect_technique,
    uint32_t phase, uint64_t frame, uint64_t heap, uint32_t slot, uint64_t frequency,
    uint32_t pass_count, const uint64_t *ticks, const char *const *names);
using X36ProfileRegister = void (*)(X36ProfileCallback);

// Optional compiler diagnostics, called only for the canonical X36 technique.
// A null pass/stage/code asks whether a one-shot snapshot is requested.
// A final null pass with stage "end" completes the snapshot. All pointers
// are transient. Only numeric statistics are persisted by the add-on.
using X36CompilerCallback = bool (*)(reshade::api::effect_runtime *, const char *pass,
    const char *stage, const void *code, size_t code_size, const char *assembly, size_t assembly_size);
using X36CompilerRegister = void (*)(X36CompilerCallback);
