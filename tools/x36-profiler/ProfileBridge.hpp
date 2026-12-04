#pragma once
#include "reshade_api.hpp"
#include <cstdint>
// Private diagnostic ABI, not a change to the public ReShade add-on API.
// 0: request statistics; 1: old query slot completed (ticks==nullptr if unavailable);
// 2: new slot submitted. Names and timestamps are valid only during the callback.
// Consumers select which technique executions to capture in phase 0.
// A false return leaves the ordinary Statistics-panel behavior unchanged.
using ReShadeProfileCallback = bool (*)(reshade::api::effect_runtime *, reshade::api::effect_technique,
    uint32_t phase, uint64_t frame, uint64_t heap, uint32_t slot, uint64_t frequency,
    uint32_t pass_count, const uint64_t *ticks, const char *const *names);
using ReShadeProfileRegister = void (*)(ReShadeProfileCallback);
// Legacy ABI aliases.
using X36ProfileCallback = ReShadeProfileCallback;
using X36ProfileRegister = ReShadeProfileRegister;
