"""Opt-in temporal repair for the Windows 5070 MV workflow."""
CHECKPOINT = 'minimax_h3_latent_upscaler_3d_conv_v2_temporal_bf16.safetensors'
MOTION_MODE = 'auto_2x'
CAPABILITY_NODE = 'BananaH3TLUCapability'
FFN_NODE = 'MiniMaxChunkFeedForward'
FFN_CHUNKS = 4
FFN_THRESHOLD = 4096
SAGE_NODE = 'PathchSageAttentionKJ'
SAGE_MODE = 'auto'


def validate_request(request, *, local5070):
    if not local5070 or request.get('h3_nvfp4') or request.get('native_sound'):
        raise ValueError('高速動態修復目前只支援本機 5070 的 PRISM INT8 原音軌工作流。')


def _combo_options(info, name, field):
    """Read legacy list choices and current ComfyUI COMBO metadata."""
    fields = info.get(name, {}).get('input', {})
    accepted = fields.get('required', {}) | fields.get('optional', {})
    spec = accepted.get(field)
    if not isinstance(spec, (list, tuple)) or not spec:
        return []
    if isinstance(spec[0], list):
        return spec[0]
    if spec[0] == 'COMBO' and len(spec) > 1 and isinstance(spec[1], dict):
        options = spec[1].get('options')
        if isinstance(options, list):
            return options
    return []


def require_capability(info):
    if FFN_NODE not in info:
        raise ValueError('第二輪 FFN 防爆缺少 MiniMaxChunkFeedForward。請安裝或更新 ComfyUI-KJNodes，重啟 ComfyUI 後再檢查修復外掛。')
    expected = {
        FFN_NODE: (('model', 'chunks', 'seq_threshold'), ('MODEL',)),
        'H3TemporalInsert': ((), ()),
        'H3AdaptiveLatentRepair': (
            ('samples', 'conditioning', 'checkpoint', 'motion_mode',
             'spatial_scale', 'untouched_spatial_denoise'), ('LATENT', 'CONDITIONING', 'STRING')),
        'H3RepairSchedule': (
            ('model', 'samples', 'scheduler', 'total_steps', 'inject', 'skip_if_unmasked'), ('SIGMAS',)),
        'H3ExactVAEDecode': (('samples', 'vae', 'hold_map', 'trim_tail_padding'), ('IMAGE',)),
        CAPABILITY_NODE: (('readiness',), ()),
    }
    missing = sorted(set(expected) - set(info))
    if missing:
        raise ValueError('高速動態修復缺少節點：' + '、'.join(missing) + '。請執行安裝包並重啟 ComfyUI。')
    for name, (inputs, outputs) in expected.items():
        node = info[name]
        fields = node.get('input', {})
        accepted = fields.get('required', {}) | fields.get('optional', {})
        if not set(inputs) <= set(accepted) or tuple(node.get('output', ())[:len(outputs)]) != outputs:
            raise ValueError(f'高速動態修復節點介面不相容：{name}。')
    status = _combo_options(info, CAPABILITY_NODE, 'readiness')
    if status != ['ready']:
        detail = status[0] if isinstance(status, list) and status else '未知狀態'
        raise ValueError('高速動態修復尚未就緒：' + str(detail))
    for name, field, value in (
        ('H3AdaptiveLatentRepair', 'checkpoint', CHECKPOINT),
        ('H3AdaptiveLatentRepair', 'motion_mode', MOTION_MODE),
        ('H3RepairSchedule', 'scheduler', 'beta'),
        ('KSamplerSelect', 'sampler_name', 'res_multistep'),
    ):
        options = _combo_options(info, name, field)
        if not isinstance(options, list) or value not in options:
            raise ValueError(f'高速動態修復不支援 {name}.{field} = {value}。')


def require_sage_capability(info):
    """Check the optional KJ Sage interface; kernel availability is tested at runtime."""
    fields = info.get(SAGE_NODE, {}).get('input', {})
    accepted = fields.get('required', {}) | fields.get('optional', {})
    if ('model' not in accepted or SAGE_MODE not in _combo_options(info, SAGE_NODE, 'sage_attention')
            or tuple(info.get(SAGE_NODE, {}).get('output', ())[:1]) != ('MODEL',)):
        raise ValueError('第二輪 SageAttention 不可用：請更新 ComfyUI-KJNodes 並安裝相容的 SageAttention，重啟 ComfyUI，或取消 Sage 勾選。')


def add_temporal_repair(graph, *, h3_nvfp4, native_sound, sparse_attention=False, sparse_final=False, sage_attention=False):
    if h3_nvfp4 or native_sound:
        raise ValueError('高速動態修復目前只支援 PRISM INT8 的原音軌片段。')

    def node(kind, **inputs):
        return {'class_type': kind, 'inputs': inputs}

    # Pass 2 has its own sampling settings and a clean model branch.
    # Pass 1 keeps its selected LoRAs, attention settings and Euler schedule.
    shift = dict(graph['8']['inputs'], model=['1', 0])
    # Independent opt-in Pass 2 patch: never inherit Pass 1 LoRAs or attention.
    # Match upstream's FFN chunking settings, scoped to Pass 2 for this A/B test.
    graph['tlu_ffn'] = node(FFN_NODE, model=['tlu_model', 0],
                            chunks=FFN_CHUNKS, seq_threshold=FFN_THRESHOLD)
    model_ref = ['tlu_ffn', 0]
    if sage_attention:
        # Native BlockSparseAttention wraps the previous attention override.
        # Install Sage first so sparse-ineligible calls (including the dense tail)
        # can fall back to Sage, without changing the first-pass model.
        graph['tlu_sage'] = node(SAGE_NODE, model=model_ref, sage_attention=SAGE_MODE)
        model_ref = ['tlu_sage', 0]
    if sparse_attention:
        graph['tlu_sparse'] = node(
            'BlockSparseAttention', model=model_ref,
            selection='sol-attn', **{'selection.tau': 1.3},
            start_percent=0.0, end_percent=1.0 if sparse_final else 0.95, dense_blocks='',
            min_tokens=20480, extra_tokens=256,
            sink_conditioning='exact_kv_and_rows', verbose=True)
        model_ref = ['tlu_sparse', 0]
    graph.update({
        'tlu_repair': node('H3AdaptiveLatentRepair',
                           samples=['13', 0], conditioning=graph['9']['inputs']['conditioning'],
                           checkpoint=CHECKPOINT, motion_mode=MOTION_MODE,
                           spatial_scale=1.0, untouched_spatial_denoise=1.0),
        'tlu_model': node(graph['8']['class_type'], **shift),
        'tlu_sigmas': node('H3RepairSchedule', model=model_ref, samples=['tlu_repair', 0],
                           scheduler='beta', total_steps=12, inject=0.42, skip_if_unmasked=True),
        'tlu_guider': node('BasicGuider', model=model_ref, conditioning=['tlu_repair', 1]),
        'tlu_sampler': node('KSamplerSelect', sampler_name='res_multistep'),
        'tlu_sample': node('SamplerCustomAdvanced', noise=['10', 0], guider=['tlu_guider', 0],
                           sampler=['tlu_sampler', 0], sigmas=['tlu_sigmas', 0],
                           latent_image=['tlu_repair', 0]),
        '14': node('H3ExactVAEDecode', samples=['tlu_sample', 0], vae=['3', 0],
                   hold_map=['tlu_repair', 2], trim_tail_padding=True),
    })
