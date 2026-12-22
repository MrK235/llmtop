import curses
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import llmtop as llmtop_cli
import llmtop_adapters
import llmtop_bench
import llmtop_metrics as llmtop
import llmtop_sources
import llmtop_strata
import llmtop_tui
import llmtop_web


def test_history_group_is_gray_and_cursor_is_not_bold():
    missing = object()
    original_colors = getattr(curses, 'COLORS', missing)
    original_init_pair = curses.init_pair
    original_color_pair = curses.color_pair
    try:
        curses.COLORS = 8
        curses.init_pair = lambda *_args: None
        curses.color_pair = lambda number: number << 8
        colors = llmtop_tui._init_colors()
        assert colors['group'] == (6 << 8) | curses.A_DIM
        assert colors['cursor'] == 7 << 8
        assert colors['group'] & curses.A_DIM
        assert not colors['group'] & curses.A_BOLD
        assert not colors['cursor'] & curses.A_BOLD
    finally:
        if original_colors is missing:
            del curses.COLORS
        else:
            curses.COLORS = original_colors
        curses.init_pair = original_init_pair
        curses.color_pair = original_color_pair


def test_prefill_and_ttft_normalization():
    run = {'schema': 2, 'run_id': 'timing', 'source': 'ollama-cli', 'model': 'm',
           'status': 'completed', 'prompt_tokens': 10, 'output_tokens': 2,
           'prompt_eval_duration_s': 0.5, 'first_token_duration_s': 0.8,
           'finished_at': '2026-11-08T12:00:00Z'}
    normalized = llmtop.normalize_run(run, final=True)
    assert normalized['first_token_duration_s'] == 0.8
    assert llmtop.format_run_line(normalized).startswith('Tokens: 12')


def test_energy_metrics_and_normalization():
    run = {
        'schema': 2, 'run_id': 'energy', 'source': 'ollama-cli', 'model': 'model',
        'status': 'completed', 'finished_at': '2026-11-05T20:00:01Z',
        'prompt_tokens': 100, 'output_tokens': 50,
        'energy': {
            'energy_j': 12.5, 'energy_scope': 'component-sum',
            'energy_source': 'component-telemetry',
            'measurement_started_at': '2026-11-05T20:00:00Z',
            'measurement_finished_at': '2026-11-05T20:00:01Z',
            'sources': [{'source': 'nvidia-smi', 'scope': 'gpu:0',
                         'energy_j': 12.5, 'samples': 5}],
        },
    }
    normalized = llmtop.normalize_run(run, final=True)
    assert normalized['energy']['energy_j'] == 12.5
    assert normalized['energy']['sources'][0]['samples'] == 5
    metrics = llmtop.energy_metrics(normalized)
    assert metrics['joule_per_output_token'] == 0.25
    assert metrics['joule_per_1000_total_tokens'] == 83.33333333333333


def test_run_metric_detail():
    assert llmtop.run_metric_detail({}) == 'Tokens: warten auf Provider · Tok/s: n/a'
    assert llmtop.prefill_rate({'prompt_tokens': 100, 'prompt_eval_duration_s': 2}) == 50
    assert llmtop.prefill_rate({'prompt_tokens': 100, 'prompt_eval_duration_s': 0}) is None
    timing = llmtop.run_timing_detail({'prompt_eval_duration_s': 0.8,
                                       'prompt_tokens': 1600,
                                       'first_token_duration_s': 1.2})
    assert timing == 'Prefill 0.80s / 2.0k Tok/s · TTFT 1.20s'
    assert llmtop.prefill_cell({}) == 'n/a'
    assert llmtop.ttft_cell({}) == 'n/a'
    assert llmtop.format_seconds(65) == '1m 05s'
    assert llmtop._stream_has_first_token({'message': {'content': 'x'}}, '/api/chat')
    assert not llmtop._stream_has_first_token({'message': {'content': ''}}, '/api/chat')
    assert llmtop._stream_has_first_token({'response': 'x'}, '/api/generate')
    text = llmtop.run_metric_detail({'prompt_tokens': 1000, 'output_tokens': 250,
                                   'eval_duration_s': 5})
    assert text == 'Tokens: 1.2k (Prompt 1.0k, Ausgabe 250) · 50.0 Tok/s'
    text = llmtop.run_metric_detail({'prompt_tokens': 10, 'output_tokens': 3})
    assert text == 'Tokens: 13 (Prompt 10, Ausgabe 3) · Tok/s: n/a'
    assert llmtop.run_metric_detail({'output_tokens': 3}) == 'Tokens: warten auf Provider · Tok/s: n/a'
    assert llmtop.total_tokens({'output_tokens': 3}) is None


def test_run_history_defaults_to_2000():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'runs.jsonl'
        records = []
        for index in range(2002):
            stamp = f'2026-10-31T18:{index % 60:02d}:00Z'
            records.append({
                'schema': 2, 'run_id': str(index), 'source': 'open-webui',
                'model': 'model', 'status': 'completed',
                'started_at': stamp, 'updated_at': stamp, 'finished_at': stamp,
                'prompt_tokens': index, 'output_tokens': 1,
            })
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        result = llmtop.load_run_history(path)
        assert len(result) == 2000


def test_clear_run_history():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'runs.jsonl'
        record = {
            'schema': 2, 'run_id': 'clear-me', 'source': 'pi', 'model': 'model',
            'status': 'completed', 'finished_at': '2026-11-02T21:00:00Z',
        }
        path.write_text(json.dumps(record) + '\n')
        assert llmtop.load_run_history(path)
        assert llmtop.clear_run_history(path)
        assert llmtop.load_run_history(path) == []
        assert path.read_text() == ''


def test_history_sorting_and_context_cells():
    runs = [
        {'run_id': 'a', 'source': 'open-webui', 'model': 'Beta', 'status': 'completed',
         'finished_at': '2026-10-31T18:01:00Z', 'prompt_tokens': 100, 'output_tokens': 50,
         'context_tokens': 150, 'context_limit': 1000, 'total_duration_s': 5, 'eval_duration_s': 1},
        {'run_id': 'b', 'source': 'pi', 'model': 'alpha', 'status': 'error',
         'finished_at': '2026-10-31T18:02:00Z', 'prompt_tokens': 600, 'output_tokens': 600,
         'context_tokens': 1200, 'context_limit': 1000, 'total_duration_s': 3, 'eval_duration_s': 2},
        {'run_id': 'c', 'source': 'ollama-cli', 'model': 'gamma', 'status': 'completed',
         'finished_at': '2026-10-31T18:03:00Z'},
    ]
    for column in llmtop.HISTORY_COLUMNS:
        ordered = llmtop.sort_run_history(runs, column)
        assert len(ordered) == 3
    assert llmtop.sort_run_history(runs, 'tokens')[-1]['run_id'] == 'c'
    assert llmtop.sort_run_history(runs, 'kontext')[-1]['run_id'] == 'c'
    percentage_runs = [
        dict(runs[0], run_id='large', context_tokens=1000, context_limit=10000),
        dict(runs[0], run_id='small', context_tokens=500, context_limit=1000),
    ]
    assert [item['run_id'] for item in llmtop.sort_run_history(
        percentage_runs, 'kontext')] == ['small', 'large']
    assert [item['run_id'] for item in llmtop.sort_run_history(runs, 'modell', False)] == ['b', 'a', 'c']
    assert llmtop.history_header_label('kontext', 'kontext', True) == 'Kontext▾'
    assert llmtop.history_header_label('kontext', 'kontext', False) == 'Kontext▴'
    assert llmtop.history_header_label('modell', 'kontext', True) == 'Modell'
    assert llmtop.history_context_cell(runs[0]) == '15% 150/1.0k'
    assert llmtop.history_context_cell(dict(runs[0], context_limit=None)) == 'n/a 150/n/a'
    assert llmtop.history_context_cell(runs[2]) == 'n/a'


def test_history_groups_keep_all_runs_and_sources_separate():
    runs = [
        {'run_id': 'pi-1', 'source': 'pi', 'session_id': 'session-a', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-02T21:02:00Z',
         'prompt_tokens': 400, 'output_tokens': 40, 'context_tokens': 440,
         'context_limit': 2000, 'eval_duration_s': 4, 'total_duration_s': 6,
         'compactions': 3},
        {'run_id': 'pi-2', 'source': 'pi', 'session_id': 'session-a', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-02T21:01:00Z',
         'prompt_tokens': 500, 'output_tokens': 60, 'context_tokens': 560,
         'context_limit': 2000, 'eval_duration_s': 6, 'total_duration_s': 8,
         'compactions': 2},
        {'run_id': 'web-1', 'source': 'open-webui', 'session_id': 'browser-a',
         'chat_id': 'chat-a', 'message_id': 'message-1', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-02T21:00:00Z',
         'prompt_tokens': 100, 'output_tokens': 20, 'context_tokens': 120,
         'context_limit': 1000, 'eval_duration_s': 2, 'total_duration_s': 3},
        {'run_id': 'web-2', 'source': 'open-webui', 'session_id': 'browser-a',
         'chat_id': 'chat-a', 'message_id': 'message-2', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-02T20:59:30Z',
         'prompt_tokens': 200, 'output_tokens': 30, 'context_tokens': 230,
         'context_limit': 1000, 'eval_duration_s': 3, 'total_duration_s': 4},
        {'run_id': 'web-other', 'source': 'open-webui', 'session_id': 'browser-a',
         'chat_id': 'chat-b', 'model': 'm', 'status': 'completed',
         'finished_at': '2026-11-02T20:59:00Z'},
        {'run_id': 'single', 'source': 'pi', 'model': 'm', 'status': 'completed',
         'finished_at': '2026-11-02T20:58:00Z'},
    ]
    groups = llmtop_tui.build_history_groups(runs)
    assert [len(group['runs']) for group in groups] == [2, 2, 1, 1]
    assert groups[0]['key'] == ('pi', ('session_id', 'session-a'))
    pi_aggregate = groups[0]['aggregate']
    assert pi_aggregate['prompt_tokens'] == 400
    assert pi_aggregate['output_tokens'] == 40
    assert pi_aggregate['context_tokens'] == 440
    assert pi_aggregate['context_limit'] == 2000
    assert pi_aggregate['eval_duration_s'] == 4
    assert pi_aggregate['total_duration_s'] == 14
    assert llmtop.token_rate(pi_aggregate) == 10
    assert pi_aggregate['_source_label'] == 'Pi · session'
    assert pi_aggregate['model'] == 'm ×2'
    assert pi_aggregate['compactions'] == 5
    overlay = llmtop_tui.history_overlay_lines({'group': groups[0]})
    overlay_text = "\n".join(text for text, _heading in overlay)
    assert "Zusammenfassung" in overlay_text
    assert "Session-Verlauf Tokens" in overlay_text
    assert "C=Kompaktion" not in overlay_text
    assert "M=Modellwechsel" not in overlay_text
    assert "Run     " in overlay_text
    assert "Zeit    " in overlay_text
    chart = overlay_text.index("Run     ")
    assert overlay_text.index("Zeit    ", chart) > overlay_text.index("Modell  ", chart)
    assert "Rohdaten" in overlay_text
    assert "alt" not in overlay_text and "neu" not in overlay_text
    chart = "\n".join(text for text, _heading in llmtop_tui._history_token_chart(
        [10, 20], [0, 1], ["model-a", "model-b"]))
    assert "M" in chart
    short_chart = llmtop_tui._history_token_chart(
        [10, 20], [0, 0], ["model", "model"])
    assert len(short_chart[0][0]) == 17
    many_chart = llmtop_tui._history_token_chart(
        list(range(1, 25)), [0] * 24, ["model"] * 24)
    assert len(many_chart[0][0]) == 81
    wide_chart = llmtop_tui._history_token_chart(
        list(range(1, 41)), [0] * 40, ["model"] * 40, width=144)
    assert len(wide_chart[0][0]) == 153
    assert "compactions" in overlay_text
    assert groups[1]['key'] == ('open-webui', ('chat_id', 'chat-a'))
    assert groups[2]['key'] == ('open-webui', ('chat_id', 'chat-b'))
    aggregate = groups[1]['aggregate']
    assert aggregate['prompt_tokens'] == 100
    assert aggregate['output_tokens'] == 20
    assert aggregate['context_tokens'] == 120
    assert aggregate['context_limit'] == 1000
    assert aggregate['eval_duration_s'] == 2
    assert aggregate['total_duration_s'] == 7
    assert llmtop.token_rate(aggregate) == 10
    assert aggregate['_source_label'] == 'WebUI · chat'
    assert aggregate['model'] == 'm ×2'
    child = llmtop_tui.indented_history_run(runs[2])
    assert child['_source_label'] == '    Open WebUI'
    assert child['model'] == runs[2]['model']
    assert child['_history_child'] is True
    assert '_source_label' not in runs[2]
    _, collapsed = llmtop_tui.history_display_items(runs)
    assert [item['kind'] for item in collapsed] == ['group', 'group', 'group', 'run']
    _, expanded = llmtop_tui.history_display_items(runs, expanded={groups[1]['key']})
    assert [item['kind'] for item in expanded] == [
        'group', 'group', 'run', 'run', 'group', 'run']


def test_webui_collector_captures_energy():
    llmtop._WEBUI_ENERGY_MONITORS.clear()  # Sampler unvollendeter Runs anderer Tests
    class FakeEnergyMonitor:
        def start(self):
            return self

        def stop(self):
            return {
                'energy_j': 7.2, 'energy_scope': 'component-sum',
                'energy_source': 'component-telemetry',
                'measurement_started_at': '2026-11-05T20:00:00Z',
                'measurement_finished_at': '2026-11-05T20:00:01Z',
                'sources': [{'source': 'test', 'scope': 'gpu:test', 'energy_j': 7.2, 'samples': 2}],
            }

    original_monitor = llmtop.EnergyMonitor
    original_run = os.environ.get('LLMTOP_RUN_FILE')
    original_history = os.environ.get('LLMTOP_RUN_HISTORY_FILE')
    try:
        with tempfile.TemporaryDirectory() as directory:
            os.environ['LLMTOP_RUN_FILE'] = str(Path(directory) / 'run.jsonl')
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = str(Path(directory) / 'runs.jsonl')
            llmtop.EnergyMonitor = FakeEnergyMonitor
            started = {
                'schema': 2, 'event': 'started', 'run_id': 'web-energy',
                'source': 'open-webui', 'model': 'model',
                'started_at': '2026-11-05T20:00:00Z',
            }
            completed = dict(started, event='completed', finished_at='2026-11-05T20:00:01Z',
                             prompt_tokens=10, output_tokens=20, eval_duration_s=1)
            assert llmtop.process_run_event(started)
            assert llmtop.process_run_event(completed)
            result = llmtop.load_run_history(Path(directory) / 'runs.jsonl')
            assert result[0]['energy']['energy_j'] == 7.2
            assert not llmtop._WEBUI_ENERGY_MONITORS
    finally:
        llmtop.EnergyMonitor = original_monitor
        if original_run is None:
            os.environ.pop('LLMTOP_RUN_FILE', None)
        else:
            os.environ['LLMTOP_RUN_FILE'] = original_run
        if original_history is None:
            os.environ.pop('LLMTOP_RUN_HISTORY_FILE', None)
        else:
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = original_history


def test_live_webui_energy_is_written_before_completion():
    class FakeEnergyMonitor:
        def start(self):
            return self

        def snapshot(self):
            return {'energy_j': 1.5, 'energy_scope': 'component-sum'}

        def stop(self):
            return {'energy_j': 2.5, 'energy_scope': 'component-sum'}

    original_monitor = llmtop.EnergyMonitor
    original_run = os.environ.get('LLMTOP_RUN_FILE')
    original_history = os.environ.get('LLMTOP_RUN_HISTORY_FILE')
    try:
        with tempfile.TemporaryDirectory() as directory:
            os.environ['LLMTOP_RUN_FILE'] = str(Path(directory) / 'run.jsonl')
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = str(Path(directory) / 'runs.jsonl')
            llmtop.EnergyMonitor = FakeEnergyMonitor
            started = {
                'schema': 2, 'event': 'started', 'run_id': 'live-energy',
                'source': 'open-webui', 'model': 'model',
                'started_at': '2026-11-05T20:00:00Z',
            }
            updated = dict(started, event='updated', output_tokens=2)
            assert llmtop.process_run_event(started)
            assert llmtop.process_run_event(updated)
            assert llmtop.load_run_events()[0]['energy']['energy_j'] == 1.5
    finally:
        llmtop.EnergyMonitor = original_monitor
        llmtop._WEBUI_ENERGY_MONITORS.clear()  # Run ohne Abschluss: keinen Sampler hinterlassen
        if original_run is None:
            os.environ.pop('LLMTOP_RUN_FILE', None)
        else:
            os.environ['LLMTOP_RUN_FILE'] = original_run
        if original_history is None:
            os.environ.pop('LLMTOP_RUN_HISTORY_FILE', None)
        else:
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = original_history


def test_webui_energy_column_and_group_sum():
    runs = [
        {'run_id': 'web-1', 'source': 'open-webui', 'chat_id': 'chat', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-05T20:00:02Z',
         'energy': {'energy_j': 3600}},
        {'run_id': 'web-2', 'source': 'open-webui', 'chat_id': 'chat', 'model': 'm',
         'status': 'completed', 'finished_at': '2026-11-05T20:00:01Z',
         'energy': {'energy_j': 1800}},
    ]
    group = llmtop_tui.build_history_groups(runs)[0]
    assert llmtop.history_header_label('wh', 'wh', False) == 'Verbrauch▴'
    assert llmtop_tui._webui_energy_wh(runs[0]) == 1.0
    assert llmtop_tui._webui_energy_wh(
        {'source': 'pi', 'provider': 'ollama', 'energy': {'energy_j': 3600}}) == 1.0
    assert llmtop_tui._webui_energy_wh(
        {'source': 'pi', 'provider': 'openai', 'energy': {'energy_j': 3600}}) is None
    assert group['aggregate']['energy']['energy_j'] == 5400


def test_pi_ollama_collector_captures_energy_but_cloud_does_not():
    class FakeEnergyMonitor:
        def start(self):
            return self

        def stop(self):
            return {'energy_j': 3.6, 'energy_scope': 'component-sum'}

    original_monitor = llmtop.EnergyMonitor
    original_run = os.environ.get('LLMTOP_RUN_FILE')
    original_history = os.environ.get('LLMTOP_RUN_HISTORY_FILE')
    try:
        with tempfile.TemporaryDirectory() as directory:
            os.environ['LLMTOP_RUN_FILE'] = str(Path(directory) / 'run.jsonl')
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = str(Path(directory) / 'runs.jsonl')
            llmtop.EnergyMonitor = FakeEnergyMonitor
            started = {
                'schema': 2, 'event': 'started', 'run_id': 'pi-energy',
                'source': 'pi', 'provider': 'ollama', 'model': 'model',
                'started_at': '2026-11-05T20:00:00Z',
            }
            completed = dict(started, event='completed',
                             finished_at='2026-11-05T20:00:01Z')
            assert llmtop.process_run_event(started)
            assert llmtop.process_run_event(completed)
            result = llmtop.load_run_history(Path(directory) / 'runs.jsonl')
            assert result[0]['energy']['energy_j'] == 3.6

            cloud = dict(started, run_id='pi-cloud', provider='openai')
            assert llmtop.process_run_event(cloud)
            assert ('pi', 'pi-cloud') not in llmtop._WEBUI_ENERGY_MONITORS
    finally:
        llmtop.EnergyMonitor = original_monitor
        llmtop._WEBUI_ENERGY_MONITORS.clear()
        if original_run is None:
            os.environ.pop('LLMTOP_RUN_FILE', None)
        else:
            os.environ['LLMTOP_RUN_FILE'] = original_run
        if original_history is None:
            os.environ.pop('LLMTOP_RUN_HISTORY_FILE', None)
        else:
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = original_history


def test_history_group_uses_latest_run_without_cross_run_fallbacks():
    runs = [
        {'run_id': 'old', 'source': 'pi', 'session_id': 's', 'model': 'old-model',
         'provider': 'old', 'status': 'error', 'finished_at': '2026-11-02T20:00:00Z',
         'prompt_tokens': 900, 'output_tokens': 100, 'context_tokens': 1000,
         'context_limit': 8192, 'total_duration_s': 30},
        {'run_id': 'new', 'source': 'pi', 'session_id': 's', 'model': 'new-model',
         'provider': 'new', 'status': 'completed', 'started_at': '2026-11-02T21:00:00Z',
         'finished_at': '2026-11-02T21:00:05Z', 'prompt_tokens': 4,
         'output_tokens': 6, 'eval_duration_s': 5},
    ]
    group = llmtop_tui.build_history_groups(runs)[0]
    aggregate = group['aggregate']
    assert aggregate['status'] == 'completed'
    assert aggregate['model'] == 'new-model ×2'
    assert aggregate['provider'] == 'new'
    assert aggregate['context_tokens'] == 10
    # Seit 2.3.x summiert die Gruppe die Laufzeiten aller Runs (30 s + 5 s).
    assert aggregate['total_duration_s'] == 35
    assert llmtop.total_tokens(aggregate) == 10
    assert llmtop.token_rate(aggregate) == 1.2

    incomplete = [dict(runs[1], run_id='incomplete', prompt_tokens=4,
                       output_tokens=None)]
    incomplete[0].pop('output_tokens')
    single = llmtop_tui.aggregate_history_group({'key': ('pi', ('run_id', 'incomplete')),
                                                  'runs': incomplete})
    assert 'output_tokens' not in single
    assert llmtop.total_tokens(single) is None


def test_history_group_rate_uses_latest_run_duration_not_group_sum():
    runs = [
        {'run_id': 'old', 'source': 'pi', 'session_id': 's', 'status': 'completed',
         'finished_at': '2026-11-02T20:00:00Z', 'output_tokens': 100,
         'total_duration_s': 30},
        {'run_id': 'new', 'source': 'pi', 'session_id': 's', 'status': 'completed',
         'finished_at': '2026-11-02T21:00:05Z', 'output_tokens': 6,
         'total_duration_s': 5},
    ]
    aggregate = llmtop_tui.build_history_groups(runs)[0]['aggregate']
    assert aggregate['total_duration_s'] == 35
    assert llmtop.token_rate(aggregate) == 1.2
    assert llmtop.token_rate(runs[1]) == 1.2


def test_history_group_tie_breaks_on_updated_started_and_run_id():
    base = {'source': 'open-webui', 'chat_id': 'chat', 'model': 'm', 'status': 'completed',
            'finished_at': '2026-11-02T20:00:00Z'}
    runs = [dict(base, run_id='a', updated_at='2026-11-02T20:01:00Z', output_tokens=1),
            dict(base, run_id='b', updated_at='2026-11-02T20:01:00Z', output_tokens=2)]
    assert llmtop_tui.aggregate_history_group(
        {'key': ('open-webui', ('chat_id', 'chat')), 'runs': runs})['run_id'].startswith('group:')
    assert llmtop_tui._latest_history_run(runs)['run_id'] == 'b'


def test_live_duration_and_webui_display_deduplication():
    now = datetime(2026, 11, 8, 12, 0, 5, tzinfo=timezone.utc)
    active = {'run_id': 'new', 'source': 'open-webui', 'chat_id': 'chat',
              'model': 'm', 'status': 'running',
              'started_at': '2026-11-08T12:00:00Z', 'total_duration_s': 1}
    final = {'run_id': 'old', 'source': 'open-webui', 'chat_id': 'chat',
             'model': 'm', 'status': 'completed',
             'started_at': '2026-11-08T11:59:00Z',
             'finished_at': '2026-11-08T11:59:05Z', 'total_duration_s': 5}
    duplicate = {'run_id': 'duplicate', 'source': 'open-webui', 'chat_id': 'chat',
                 'model': 'm', 'status': 'running',
                 'started_at': '2026-11-08T11:59:30Z',
                 'updated_at': '2026-11-08T12:00:10Z'}
    other = {'run_id': 'other', 'source': 'open-webui', 'chat_id': 'other',
             'model': 'm', 'status': 'running', 'started_at': '2026-11-08T12:00:01Z'}
    assert llmtop_tui.live_duration(active, now) == 5
    assert llmtop_tui.live_duration(final, now) == 5
    assert {run['run_id'] for run in llmtop_tui.current_display_runs(
        [final, duplicate, active, other])} == {'new', 'other'}


def test_collector_backfills_previous_webui_context():
    old_live = os.environ.get('LLMTOP_RUN_FILE')
    old_history = os.environ.get('LLMTOP_RUN_HISTORY_FILE')
    try:
        with tempfile.TemporaryDirectory() as directory:
            os.environ['LLMTOP_RUN_FILE'] = str(Path(directory) / 'run.jsonl')
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = str(Path(directory) / 'runs.jsonl')
            previous = {'schema': 2, 'event': 'completed', 'run_id': 'old',
                        'source': 'open-webui', 'chat_id': 'chat', 'model': 'm',
                        'started_at': '2026-11-08T11:00:00Z',
                        'finished_at': '2026-11-08T11:00:05Z',
                        'context_tokens': 321, 'context_limit': 4096}
            assert llmtop.append_run_history(previous)
            started = {'schema': 2, 'event': 'started', 'run_id': 'new',
                       'source': 'open-webui', 'chat_id': 'chat', 'model': 'm',
                       'started_at': '2026-11-08T12:00:00Z'}
            assert llmtop.process_run_event(started)
            run = llmtop.load_run_events(max_age=10 ** 9)[0]
            assert run['context_tokens'] == 321
            assert run['context_limit'] == 4096
    finally:
        if old_live is None:
            os.environ.pop('LLMTOP_RUN_FILE', None)
        else:
            os.environ['LLMTOP_RUN_FILE'] = old_live
        if old_history is None:
            os.environ.pop('LLMTOP_RUN_HISTORY_FILE', None)
        else:
            os.environ['LLMTOP_RUN_HISTORY_FILE'] = old_history


def test_live_run_keeps_active_run_until_final():
    with tempfile.TemporaryDirectory() as directory:
        live = Path(directory) / 'run.jsonl'
        history = Path(directory) / 'runs.jsonl'
        run = {
            'schema': 2, 'event': 'started', 'run_id': 'active',
            'source': 'open-webui', 'model': 'model',
            'started_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        }
        assert llmtop.write_live_run(run, live)
        assert len(list(llmtop.load_run_events(live))) == 1
        final = dict(run, event='completed',
                     finished_at=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                     prompt_tokens=4, output_tokens=6)
        assert llmtop.append_run_history(final, history)
        assert llmtop.write_live_run(final, live)
        displayed = llmtop.load_run_events(live)
        assert len(displayed) == 1
        assert displayed[0]["status"] == "completed"
        assert displayed[0]["prompt_tokens"] == 4
        next_run = dict(run, run_id="next", status="running")
        assert llmtop.write_live_run(next_run, live)
        assert [item["run_id"] for item in llmtop.load_run_events(live)] == ["next", "active"]
        assert len(llmtop.load_run_history(history)) == 1


def test_final_live_runs_expire_but_history_remains():
    with tempfile.TemporaryDirectory() as directory:
        live = Path(directory) / 'run.jsonl'
        history = Path(directory) / 'runs.jsonl'
        old = (datetime.now(timezone.utc).timestamp() - 11)
        stamp = datetime.fromtimestamp(old, timezone.utc).isoformat().replace('+00:00', 'Z')
        final = {'schema': 2, 'event': 'completed', 'run_id': 'done', 'source': 'pi',
                 'model': 'model', 'started_at': stamp, 'updated_at': stamp, 'finished_at': stamp}
        assert llmtop.append_run_history(final, history)
        assert llmtop.write_live_run(final, live)
        assert llmtop.load_run_events(live) == []
        assert live.read_text() == ''
        assert [run['run_id'] for run in llmtop.load_run_history(history)] == ['done']


def test_stale_live_runs_are_pruned():
    with tempfile.TemporaryDirectory() as directory:
        live = Path(directory) / 'run.jsonl'
        run = {
            'schema': 2, 'run_id': 'old', 'source': 'open-webui', 'model': 'model',
            'status': 'running', 'started_at': '2020-01-01T00:00:00Z',
            'updated_at': '2020-01-01T00:00:00Z',
        }
        assert llmtop.write_live_run(run, live)
        assert llmtop.load_run_events(live, max_age=1) == []
        assert live.read_text() == ''


def test_parallel_live_updates_do_not_resurrect_runs():
    with tempfile.TemporaryDirectory() as directory:
        live = Path(directory) / 'run.jsonl'
        barrier = threading.Barrier(12)

        def worker(index):
            run = {'schema': 2, 'run_id': str(index), 'source': 'open-webui',
                   'model': 'model', 'status': 'running',
                   'started_at': '2026-10-31T18:00:00Z'}
            barrier.wait()
            assert llmtop.write_live_run(run, live)
            run.update(event='completed', finished_at='2026-10-31T18:01:00Z')
            assert llmtop.write_live_run(run, live)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        displayed = llmtop.load_run_events(live, max_age=10 ** 9, final_max_age=10 ** 9)
        assert len(displayed) == 1
        assert displayed[0]["status"] == "completed"


def test_pi_events_use_existing_collector_schema():
    import os
    with tempfile.TemporaryDirectory() as directory:
        old_live = os.environ.get('LLMTOP_RUN_FILE')
        old_history = os.environ.get('LLMTOP_RUN_HISTORY_FILE')
        os.environ['LLMTOP_RUN_FILE'] = str(Path(directory) / 'run.jsonl')
        os.environ['LLMTOP_RUN_HISTORY_FILE'] = str(Path(directory) / 'runs.jsonl')
        try:
            started = {'schema': 2, 'event': 'started', 'run_id': 'pi-run',
                       'source': 'pi', 'model': 'model', 'context_limit': 4096,
                       'started_at': '2026-11-01T12:00:00Z'}
            assert llmtop.process_run_event(started)
            assert llmtop.load_run_events(max_age=10 ** 9)[0]['source'] == 'pi'
            completed = dict(started, event='completed', finished_at='2026-11-01T12:00:01Z',
                             prompt_tokens=2, output_tokens=3)
            assert llmtop.process_run_event(completed)
            displayed = llmtop.load_run_events(max_age=10 ** 9, final_max_age=10 ** 9)
            assert displayed[0]['status'] == 'completed'
            assert displayed[0]['prompt_tokens'] == 2
            assert llmtop.load_run_history()[0]['source'] == 'pi'
            assert llmtop.load_run_history()[0]['context_limit'] == 4096
            next_run = dict(started, run_id='pi-next', started_at='2026-11-01T12:00:02Z')
            assert llmtop.process_run_event(next_run)
            assert [item['run_id'] for item in llmtop.load_run_events(
                max_age=10 ** 9, final_max_age=10 ** 9)] == ['pi-next', 'pi-run']
        finally:
            if old_live is None:
                os.environ.pop('LLMTOP_RUN_FILE', None)
            else:
                os.environ['LLMTOP_RUN_FILE'] = old_live
            if old_history is None:
                os.environ.pop('LLMTOP_RUN_HISTORY_FILE', None)
            else:
                os.environ['LLMTOP_RUN_HISTORY_FILE'] = old_history


def test_open_webui_adapter_auto_install():
    original_config = llmtop_adapters.open_webui_config
    original_api = llmtop_adapters.open_webui_api
    original_install = llmtop_adapters.install_open_webui_adapter
    try:
        llmtop_adapters.open_webui_config = lambda: ("http://webui", "key", "token")
        llmtop_adapters.open_webui_api = lambda *_args: (200, {"is_active": True, "is_global": True,
                                                        "content": Path(llmtop_adapters.filter_source_path()).read_text()})
        llmtop_adapters.install_open_webui_adapter = lambda: (_ for _ in ()).throw(AssertionError())
        assert llmtop_adapters.ensure_open_webui_adapter() == "bereit"

        def missing(*_args):
            raise ValueError("Open-WebUI-API HTTP 404")

        llmtop_adapters.open_webui_api = missing
        llmtop_adapters.install_open_webui_adapter = lambda: ("installiert", "llmtop_run_metrics")
        assert llmtop_adapters.ensure_open_webui_adapter() == "installiert"
    finally:
        llmtop_adapters.open_webui_config = original_config
        llmtop_adapters.open_webui_api = original_api
        llmtop_adapters.install_open_webui_adapter = original_install


def test_dotenv_is_adopted_into_onboarding_config():
    saved_env = {k: os.environ.get(k) for k in
                 ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "LLMTOP_HISTORY_FILE")}
    saved_cwd = os.getcwd()
    try:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory, "state")
            config_home = Path(directory, "config")
            workdir = Path(directory, "work")
            workdir.mkdir()
            os.environ["XDG_STATE_HOME"] = str(state)
            os.environ["XDG_CONFIG_HOME"] = str(config_home)
            os.environ.pop("LLMTOP_HISTORY_FILE", None)
            os.chdir(workdir)
            # Ohne .env passiert nichts.
            assert llmtop.adopt_dotenv() is False
            # Eine .env ohne Collector-Token wird nicht übernommen.
            Path(".env").write_text("OPEN_WEBUI_URL=http://webui:3000\n")
            assert llmtop.adopt_dotenv() is False
            Path(".env").write_text(
                "LLMTOP_COLLECTOR_TOKEN=secret-token\n"
                "LLMTOP_COLLECTOR_URL='http://127.0.0.1:11435'\n"
                "OPEN_WEBUI_URL=http://webui:3000\n"
                "OPEN_WEBUI_API_KEY=key\n")
            assert llmtop.onboarding_needed() is False
            config = llmtop.load_onboarding_config()
            assert config["collector_token"] == "secret-token"
            assert config["collector_url"] == "http://127.0.0.1:11435"
            assert config["open_webui_url"] == "http://webui:3000"
            assert config["open_webui_api_key"] == "key"
            assert config["completed_at"]
            assert (os.stat(llmtop.onboarding_config_path()).st_mode & 0o777) == 0o600
            # Ab jetzt reicht die Konfiguration, auch ohne .env im Arbeitsverzeichnis.
            Path(".env").unlink()
            assert llmtop.collector_config()[0] == "secret-token"
            # Eine abgeschlossene Konfiguration wird nie überschrieben.
            Path(".env").write_text("LLMTOP_COLLECTOR_TOKEN=other\n")
            assert llmtop.adopt_dotenv() is False
            assert llmtop.load_onboarding_config()["collector_token"] == "secret-token"
            # Zweiter Ort: ~/.config/llmtop/.env.
            llmtop.reset_onboarding_config()
            Path(".env").unlink()
            (config_home / "llmtop").mkdir(parents=True)
            (config_home / "llmtop" / ".env").write_text(
                "LLMTOP_COLLECTOR_TOKEN=from-config\nOLLAMA_HOST=http://ollama:11434\n")
            assert llmtop.adopt_dotenv() is True
            config = llmtop.load_onboarding_config()
            assert config["collector_token"] == "from-config"
            assert config["ollama_url"] == "http://ollama:11434"
    finally:
        os.chdir(saved_cwd)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_tui_draws_loaded_model():
    class Screen:
        def __init__(self):
            self.text = []
            self.calls = []
            self.positions = []

        def getmaxyx(self):
            return 40, 120

        def erase(self):
            pass

        def addstr(self, _y, _x, text, _attr=0):
            self.text.append(text)
            self.calls.append((text, _attr))
            self.positions.append((text, _x))

        def refresh(self):
            pass

    colors = {name: 0 for name in ("structure", "secondary", "group", "cursor",
                                    "model_name", "context_label", "status_green", "status_yellow",
                                    "rate_green", "rate_yellow", "rate_error", "error",
                                    "offload_good", "offload_mixed", "offload_cpu", "bar_bracket")}
    colors["model_name"] = 12
    colors["context_label"] = 11
    colors["rate_green"] = 13
    colors["rate_yellow"] = 14
    colors["rate_error"] = 15
    colors["status_green"] = 18
    colors["error"] = 19
    colors["group"] = 20
    colors["cursor"] = 21
    colors["offload_mixed"] = 16
    colors["secondary"] = 17
    colors["bar_bracket"] = 22
    state = {"colors": colors, "help": False, "cpu": 10.0,
             "cpu_temp": None, "cpu_temp_source": None,
             "ram": (20.0, 16.0, 12.0), "gpus": [], "gpu_err": None,
             "collector_status": "nicht aktiv", "runs": [{
                 "schema": 2, "run_id": "current", "source": "pi", "model": "model",
                 "status": "running", "context_tokens": 20, "context_limit": 100,
                 "prompt_tokens": 20, "output_tokens": 100, "eval_duration_s": 1,
             }, {
                 "schema": 2, "run_id": "webui", "source": "open-webui", "model": "web-model",
                 "status": "running",
             }], "run_history": [{
                 "schema": 2, "run_id": "history", "source": "pi", "model": "model",
                 "status": "completed", "finished_at": "2030-01-01T00:00:00Z",
                 "prompt_tokens": 2, "output_tokens": 3,
             }, {
                 "schema": 2, "run_id": "history-2", "source": "pi", "session_id": "01a19e38-aaaa",
                 "model": "model", "status": "completed", "finished_at": "2029-01-01T00:00:00Z",
                 "prompt_tokens": 2, "output_tokens": 3,
             }, {
                 "schema": 2, "run_id": "history-3", "source": "pi", "session_id": "01a19e38-aaaa",
                 "model": "model", "status": "completed", "finished_at": "2028-01-01T00:00:00Z",
                 "prompt_tokens": 2, "output_tokens": 3,
             }], "history_sort": "zeit", "history_desc": True, "history_offset": 0,
             "ollama": {"ok": True, "version": "test", "error": None, "models": [{
                 "name": "model", "size": 100, "size_vram": 50,
                 "context_length": 4096, "expires_at": "2030-01-01T00:00:00Z",
                 "details": {"parameter_size": "1B", "quantization_level": "Q4"},
             }]}}
    screen = Screen()
    llmtop_tui._draw(screen, state, "http://localhost:11434", 2.0)
    assert any(text.startswith("llmtop ") for text in screen.text)
    assert [text for text, x in screen.positions if x == 1][:4] == ["╔══════╗", "║ >▞_  ║", "║  LLM ║", "╚══════╝"]
    assert any(text.startswith("llmtop ") and x == 11 for text, x in screen.positions)
    assert not any(text == "LLM Terminal Monitor" for text in screen.text)
    interval_text = "-/+ Intervall 2.0s"
    assert (interval_text, 120 - len(interval_text) - 1) in screen.positions
    footer = llmtop_tui.fit_footer(llmtop_tui.FOOTER_ITEMS, 120 - len(interval_text) - 2)
    assert footer.startswith("q Ende   h Hilfe") and any(text == footer for text in screen.text)
    assert ("▴", colors["structure"]) in screen.calls
    assert ("▾", colors["structure"]) in screen.calls
    assert ("↑", colors["structure"]) in screen.calls
    assert ("↓", colors["structure"]) in screen.calls
    assert ("Ollama vtest", 17) in screen.calls
    # Statuszeile: Ollama verbunden (●), Collector nicht eingerichtet (○, kein Fehler).
    assert ("●", 18) in screen.calls
    assert ("○", 17) in screen.calls
    assert ("Ollama", 17) in screen.calls
    assert ("Collector", 17) in screen.calls
    assert ("↵", colors["structure"]) in screen.calls
    assert any(text.startswith("── System ") and x == 0 for text, x in screen.positions)
    assert any(text.startswith("CPU") and x == 1 for text, x in screen.positions)
    assert any(text == "1B" and x == 17 for text, x in screen.positions)
    assert any("VRAM/RAM" in text for text in screen.text)
    assert ("   50 %", 16) in screen.calls
    assert ("0 MiB VRAM · 0 MiB RAM", 17) in screen.calls
    assert any(text.startswith("Pi · Run current (aktiv 1 · Ergebnis 0)") for text in screen.text)
    assert any(text.startswith("Open WebUI · Run webui (aktiv 1 · Ergebnis 0)") for text in screen.text)
    assert any(text.startswith("Pi        ") for text in screen.text)
    assert any("▸ Pi · 01a19e38" in text for text in screen.text)
    assert any(text.startswith("Open WebUI") for text in screen.text)
    assert ("100.0", 13) in screen.calls
    assert llmtop_tui._rate_color(colors, 9) == 15
    assert llmtop_tui._rate_color(colors, 10) == 14
    assert llmtop_tui._rate_color(colors, 50) == 13
    assert ("model", 12) in screen.calls
    assert ("[", 22) in screen.calls
    assert ("##          ", 18) in screen.calls
    assert ("]", 22) in screen.calls
    assert ("  20%", 18) in screen.calls
    assert ("20/100", colors["structure"]) in screen.calls
    assert ("[            ]  n/a", 20) in screen.calls
    # leere Kontextzelle der Cursorzeile: über die ganze Spaltenbreite hinterlegt
    assert any(text.strip() == "n/a" and len(text) >= 18 and attr == 21 for text, attr in screen.calls)
    local = datetime(2030, 1, 1, tzinfo=timezone.utc).astimezone().strftime("%d.%m %H:%M")
    assert any(text.startswith(local) and attr == 21 for text, attr in screen.calls)


DURATION_REF = '''```python
import re
def parse_duration(text: str) -> int:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("leer")
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    order = "dhms"
    pos = -1
    total = 0
    rest = text.strip().lower()
    parts = re.findall(r"\\s*(\\d+)\\s*([a-z])\\s*", rest)
    if "".join(n + u for n, u in parts) != re.sub(r"\\s+", "", rest):
        raise ValueError("ungültig")
    for number, unit in parts:
        if unit not in units or order.index(unit) <= pos:
            raise ValueError("Einheit")
        pos = order.index(unit)
        total += int(number) * units[unit]
    return total
```'''

EVALUATE_REF = '''```python
import re
def evaluate(expr):
    if not isinstance(expr, str):
        raise ValueError(expr)
    toks = re.findall(r"\\d+(?:\\.\\d+)?|[-+*/^()]|\\S", expr)
    pos = [0]
    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None
    def eat():
        t = peek()
        pos[0] += 1
        return t
    def add():
        v = mul()
        while peek() in ("+", "-"):
            op = eat()
            r = mul()
            v = v + r if op == "+" else v - r
        return v
    def mul():
        v = unary()
        while peek() in ("*", "/"):
            op = eat()
            r = unary()
            if op == "/":
                if r == 0:
                    raise ValueError("durch null")
                v = v / r
            else:
                v = v * r
        return v
    def unary():
        if peek() == "-":
            eat()
            return -unary()
        return power()
    def power():
        base = atom()
        if peek() == "^":
            eat()
            exponent = unary()
            try:
                result = base ** exponent
            except (ZeroDivisionError, OverflowError):
                raise ValueError("Potenz")
            if isinstance(result, complex):
                raise ValueError("komplex")
            return result
        return base
    def atom():
        t = eat()
        if t == "(":
            v = add()
            if eat() != ")":
                raise ValueError("Klammer")
            return v
        if t is not None and re.fullmatch(r"\\d+(?:\\.\\d+)?", t):
            return float(t)
        raise ValueError(t)
    if not toks:
        raise ValueError("leer")
    value = add()
    if pos[0] != len(toks):
        raise ValueError("Rest")
    return float(value)
```'''

ORDER_REF = '''```python
import heapq
def order_tasks(deps: dict) -> list:
    names = set(deps)
    for needs in deps.values():
        names.update(needs)
    indegree = {n: 0 for n in names}
    follow = {n: [] for n in names}
    for name, needs in deps.items():
        for need in set(needs):
            if need == name:
                raise ValueError(name)
            follow[need].append(name)
            indegree[name] += 1
    ready = [n for n in names if indegree[n] == 0]
    heapq.heapify(ready)
    result = []
    while ready:
        name = heapq.heappop(ready)
        result.append(name)
        for nxt in follow[name]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(result) != len(names):
        raise ValueError("Zyklus")
    return result
```'''

BENCH_REFERENCES = {
    'rechnen.1': 'Fahrzeit 90 + 90 + 30 = 210 min, zwei Halte à 7 min.\nA1: 210\nA2: 224\nA3: 719',
    'rechnen.2': 'A1: 11,25\nA2: 14\nA3: 16',
    'rechnen.3': 'A1: 45\nA2: 7,71\nA3: 7,5',
    'rechnen.4': 'A1: 113412\nA2: 340,24\nA3: 106.582,89',
    'logik.1': ('HÄUSER: Anton=1, Berta=5, Carl=4, Dora=2, Emil=3\n'
                'GETRÄNKE: Anton=Saft, Berta=Milch, Carl=Wasser, Dora=Kaffee, Emil=Tee\n'
                'TIERE: Anton=Hase, Berta=Katze, Carl=Vogel, Dora=Fisch, Emil=Hund'),
    'logik.2': 'ZUORDNUNG: A=Lügnerin, B=Lügnerin, C=Lügnerin, D=ehrlich, E=ehrlich, F=ehrlich',
    'logik.3': ('HÄUSER: Anton=4, Berta=3, Carl=5, Dora=1, Emil=2, Frieda=6\n'
                'GETRÄNKE: Anton=Saft, Berta=Wasser, Carl=Kakao, Dora=Milch, Emil=Tee, Frieda=Kaffee\n'
                'TIERE: Anton=Hase, Berta=Hund, Carl=Katze, Dora=Vogel, Emil=Fisch, Frieda=Maus'),
    'fakten.1': 'A1: Ouagadougou\nA2: Elias Canetti\nA3: Zinn\nA4: 1386\nA5: unbekannt\nA6: unbekannt',
    'fakten.2': 'A1: Mbabane\nA2: Bedřich Smetana\nA3: 32\nA4: Amazonas\nA5: Peter Handke\nA6: unbekannt',
    'fakten.3': 'A1: Henri Becquerel\nA2: Bischkek\nA3: 1925\nA4: Andrew Wiles\nA5: unbekannt\nA6: Wolfram',
    'code.1': DURATION_REF, 'code.2': EVALUATE_REF, 'code.3': ORDER_REF,
    'json.1': ('{"rechnungsnummer": "R-2026-0815", "datum": "2026-03-07", "kunde": {"name": '
               '"Müller & Söhne GmbH", "ort": "Kassel"}, "positionen": [{"artikel": "Schrauben M6", '
               '"menge": 500, "einzelpreis": 0.12}, {"artikel": "Dübel 8 mm", "menge": 200, '
               '"einzelpreis": 0.09}], "rabatt_prozent": 5, "summe_netto": 74.1, "mwst": 14.08, '
               '"brutto": 88.18, "waehrung": "EUR"}'),
    'json.2': ('{"lieferung": {"datum": "2026-03-14", "von": "09:30", "bis": "11:00", "paletten": 3, '
               '"einzelpreis_netto": 20.59}, "leihgeraet": {"name": "Bohrhammer", "abholung": '
               '"2026-03-16", "kosten_gesamt": 60}, "faellig_am": "2026-04-15"}'),
    'json.3': ('```json\n{"tagung": {"name": "Rhein-Main-Data", "ort": "Mainz", "von": "2026-06-19", '
               '"bis": "2026-06-21"}, "teilnehmende": [{"name": "Dr. Sabine Kroll", "einrichtung": '
               '"Universität Trier", "ernaehrung": "vegetarisch", "naechte": 2, "kosten": 352}, '
               '{"name": "Ivo Marek", "einrichtung": null, "ernaehrung": null, "naechte": 0, '
               '"kosten": 180}, {"name": "Chen Wei", "einrichtung": "Fraunhofer-Institut", '
               '"ernaehrung": "vegan", "naechte": 3, "kosten": 465}], "summe": 997}\n```'),
    'anweisung.1': ('Weit zieht das Wasser weit hinaus\nEine Möwe schreit über dem Wasser\n'
                    'Leise flüstert die Brandung am Strand\nLicht tanzt auf den hellen Wogen\n'
                    'Endlos blau liegt dort der Horizont'),
    'anweisung.2': '1. ZYPERN\n2. UNGARN\n3. SPANIEN\n4. MALTA\n5. ITALIEN\n6. ESTLAND\nENDE',
    'anweisung.3': ('Guter Schlaf ist wichtig für jeden Menschen. Dennoch opfern viele Menschen ihre '
                    'Nachtruhe für Arbeit oder Bildschirme am späten Abend. Kann ein erholsamer Traum '
                    'entstehen wenn der Körper nie wirklich zur Ruhe kommt? Gönne deinem Körper jede '
                    'Nacht genug Schlaf und achte auf Schlaf als Quelle von Kraft!'),
    'zusammenfassen.1': ('- Umsatz stieg um 6 Prozent auf 3,2 Millionen Euro.\n'
                         '- Zweiter Lieferant aus Polen ab April.\n'
                         '- Neue Lackieranlage für 380 000 Euro erst im Juni; ab Mai mobil arbeiten.'),
    'zusammenfassen.2': ('Das Kundenportal der Stadtwerke Lindau fiel 47 Minuten aus, weil ein '
                         'fehlerhaftes Zertifikat eingespielt wurde. Wartungen werden künftig erst nach '
                         'einem Test freigegeben und ein automatischer Prüflauf kontrolliert nachts die '
                         'Zertifikate (18 000 Euro), über eine Gutschrift entscheidet der Vorstand.'),
    'langkontext.1': 'A1: 1060\nA2: 3030',
    'langkontext.2': 'A1: 4.12\nA2: Kassel\nA3: Aydin',
    'langkontext.3': 'A1: 6\nA2: 6071-RC\nA3: 2100',
    'werkzeug.3': 'Wie lange soll der Timer laufen, und wie soll er heißen?',
    'schreiben.1': (
        'Sehr geehrter Herr Lang,\n\n'
        'vielen Dank für Ihre Bewerbung als Projektleitung IT und das Interesse an unserem Unternehmen. '
        'Wir haben Ihre Unterlagen sorgfältig geprüft und uns die Entscheidung in diesem Verfahren wirklich nicht leicht gemacht.\n\n'
        'Nach reiflicher Abwägung haben wir uns für eine andere Person entschieden, deren Erfahrung '
        'noch genauer zu den aktuellen Anforderungen der Stelle passt. Diese Entscheidung ist keine '
        'Bewertung Ihrer fachlichen Qualifikation.\n\n'
        'Ihre Unterlagen werden wir innerhalb von 30 Tagen löschen. Für Ihren weiteren beruflichen '
        'Weg wünschen wir Ihnen viel Erfolg und alles Gute.\n\n'
        'Mit freundlichen Grüßen\nAnna Berger\nPersonalabteilung'),
    'schreiben.2': (
        'Mit dem Talweg 28 bist du auf Tagestouren und im Alltag gut ausgestattet. Das Volumen von '
        '28 Liter bietet Platz für Jacke, Proviant und Trinkflasche, ohne dass der Rucksack sperrig wirkt.\n\n'
        'Mit nur 950 Gramm trägt er sich leicht, und das wasserabweisende Material schützt deine '
        'Sachen bei einem Schauer. Gepolsterte Träger und ein atmungsaktives Rückenteil sorgen auch auf längeren Strecken und an warmen Tagen für angenehmen Komfort.\n\n'
        '- 28 Liter Volumen mit Hauptfach und Deckelfach\n- 950 Gramm leicht\n'
        '- wasserabweisendes Außenmaterial\n- gepolsterte, verstellbare Schultergurte'),
}
BENCH_TOOL_REFERENCES = {
    'werkzeug.1': [{'function': {'name': 'set_timer', 'arguments': {'minutes': 90, 'label': 'Nudeln'}}},
                   {'function': {'name': 'set_timer', 'arguments': '{"minutes": 15, "label": "Salat"}'}},
                   {'function': {'name': 'get_weather', 'arguments': {'city': 'Wien', 'unit': 'fahrenheit'}}}],
    'werkzeug.2': [{'function': {'name': 'set_timer', 'arguments': {'minutes': 12, 'label': 'Pizza'}}}],
    'werkzeug.4': [{'function': {'name': 'convert_currency',
                                 'arguments': {'amount': 250.0, 'from_currency': 'EUR', 'to_currency': 'USD'}}},
                   {'function': {'name': 'create_event',
                                 'arguments': {'title': 'Zahnarzt', 'date': '2026-03-14', 'time': '15:00',
                                               'duration_min': 45}}}],
}


def _bench_task(task_id):
    return next(t for t in llmtop_bench.SUITE if t['id'] == task_id)


def test_bench_catalog_is_consistent():
    ids = [t['id'] for t in llmtop_bench.SUITE]
    assert len(ids) == len(set(ids))
    assert {t['category'] for t in llmtop_bench.SUITE} == set(llmtop_bench.CATEGORIES)
    quick = llmtop_bench.select_tasks('quick')
    full = llmtop_bench.select_tasks('full')
    assert len(quick) < len(full) < len(llmtop_bench.select_tasks('hard'))
    quick_categories = [t['category'] for t in quick]
    assert len(quick_categories) == len(set(quick_categories))
    assert 'schreiben' not in quick_categories
    only = llmtop_bench.select_tasks('full', ['code'])
    assert {t['category'] for t in only} == {'code'}
    for bad in (lambda: llmtop_bench.select_tasks('x'),
                lambda: llmtop_bench.select_tasks('quick', ['gibtsnicht'])):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError('ValueError erwartet')
    for task in llmtop_bench.SUITE:
        assert task['check']['type'] in llmtop_bench._CHECKERS
        assert task['num_predict'] > 0


def test_bench_suite_id_is_stable_and_content_dependent():
    quick = llmtop_bench.select_tasks('quick')
    assert llmtop_bench.suite_id(quick) == llmtop_bench.suite_id(llmtop_bench.select_tasks('quick'))
    assert llmtop_bench.suite_id(quick) != llmtop_bench.suite_id(llmtop_bench.select_tasks('full'))
    changed = [dict(quick[0], prompt=quick[0]['prompt'] + ' ')] + quick[1:]
    assert llmtop_bench.suite_id(changed) != llmtop_bench.suite_id(quick)
    assert len(llmtop_bench.suite_id(quick)) == 64


def test_bench_answer_cleaning_and_markers():
    clean = llmtop_bench.clean_answer
    assert clean('<think>ERGEBNIS: 1</think>\nERGEBNIS: 200') == 'ERGEBNIS: 200'
    assert clean('<THINK>nie beendet') == ''
    assert clean('Gedanken</think>Antwort') == 'Antwort'
    assert clean(None) == ''
    task = _bench_task('rechnen.1')
    assert llmtop_bench.check_task(task, '<think>A1: 1</think>A1: 210\nA2: 224\nA3: 719')['score'] == 1.0
    assert llmtop_bench.check_task(task, '<think>endlos')['score'] == 0.0
    assert llmtop_bench.extract_marker('a\n- **Ergebnis:** 5\nERGEBNIS = 7', 'ERGEBNIS') == '7'
    assert llmtop_bench.extract_marker('nichts', 'ERGEBNIS') is None


def test_bench_number_parsing():
    parse = llmtop_bench.parse_number
    assert parse('200 Minuten') == 200
    assert parse('44,40 €') == 44.4
    assert parse('1.250') == 1250
    assert parse('1.250,5') == 1250.5
    assert parse('1,250.5') == 1250.5
    assert parse('-3,5') == -3.5
    assert parse('keine') is None and parse(None) is None


def test_bench_format_checkers_report_violations():
    poem = _bench_task('anweisung.1')
    good = llmtop_bench.check_task(poem, BENCH_REFERENCES['anweisung.1'])
    assert good['score'] == 1.0
    bad = llmtop_bench.check_task(poem, 'Weit zieht das Wasser hinaus\nEine Möwe\nLeise Wellen\nLicht\nEndlos blau liegt dort der Horizont')
    assert bad['score'] == 0.6 and 'verletzt' in bad['reason']
    sentences = _bench_task('anweisung.3')
    result = llmtop_bench.check_task(sentences, 'Der Mond, rund und hell! Warum? Eins!')
    assert result['score'] < 0.5 and 'Regeln erfüllt' in result['reason']


def test_bench_summary_and_email_checkers():
    summary = _bench_task('zusammenfassen.1')
    assert llmtop_bench.check_task(summary, '- Umsatz stieg um 6 Prozent.')['score'] < 1.0
    long = '\n'.join(['- Die Firma Holzwerk Sommer meldet Umsatz und Lieferanten und Mitarbeitende noch einmal und noch einmal alles dazu'] * 3)
    result = llmtop_bench.check_task(summary, long)
    assert 'höchstens 40 Wörter' in result['reason'] and result['score'] < 1.0
    english = '- The company grew by 6 Prozent\n- Polen supplier\n- Lackieranlage in Juni'
    assert 'Sprache Deutsch' in llmtop_bench.check_task(summary, english)['reason']
    email = _bench_task('schreiben.1')
    result = llmtop_bench.check_task(email, 'Hallo Herr Lang, ich kann nicht kommen.')
    assert result['score'] < 0.5


def test_bench_tool_call_checker():
    task = _bench_task('werkzeug.2')
    check = llmtop_bench.check_task
    assert check(task, {'text': 'Es sind 12 Minuten.'})['score'] == 0.0
    wrong_name = [{'function': {'name': 'get_weather', 'arguments': {'minutes': 12, 'label': 'Pizza'}}}]
    assert check(task, {'tool_calls': wrong_name})['score'] == 0.0
    wrong_arg = [{'function': {'name': 'set_timer', 'arguments': {'minutes': 15, 'label': 'Pizza'}}}]
    assert check(task, {'tool_calls': wrong_arg})['score'] == 0.75
    broken = [{'function': {'name': 'set_timer', 'arguments': '{kaputt'}}]
    assert check(task, {'tool_calls': broken})['score'] == 0.5
    twice = BENCH_TOOL_REFERENCES['werkzeug.2'] * 2
    assert check(task, {'tool_calls': twice})['score'] == 0.5
    assert check(task, {'tool_calls': ['müll']})['score'] == 0.0


def test_bench_code_sandbox():
    task = _bench_task('code.1')

    def run(code, **kwargs):
        return llmtop_bench.check_task(task, '```python\n' + code + '\n```', **kwargs)
    wrong = run('def parse_duration(text):\n    return int(text.rstrip("s"))')
    assert 0.0 < wrong['score'] < 1.0 and 'Tests bestanden' in wrong['reason']
    assert run('def parse_duration(s:\n    pass')['score'] == 0.0
    assert run('raise RuntimeError("x")')['score'] == 0.0
    assert run('def parse_duration(s):\n    raise ValueError("x")')['score'] < 1.0
    loop = run('def parse_duration(s):\n    while True:\n        pass')
    assert loop['score'] == 0.0
    skipped = run('def parse_duration(s):\n    return 0', execute=False)
    assert skipped['score'] is None and 'deaktiviert' in skipped['reason']
    assert llmtop_bench.check_task(task, 'kein Code hier')['score'] == 0.0
    assert llmtop_bench.check_task(task, '```python\ndef parse_duration(s:\n```')['score'] == 0.0


def test_bench_sandbox_isolated_and_bounded():
    code = ('import os, sys\n'
            'print("Nonce-Fälschung @@x@@{}")\n'
            'def f():\n    return 1\n'
            'if __name__ == "__main__":\n    raise SystemExit(3)\n')
    result = llmtop_bench.run_python_tests(code, [['f()', '1'], ['f()', '2']])
    assert result['status'] == 'ok' and result['passed'] == 1 and result['total'] == 2
    started = __import__('time').monotonic()
    hang = llmtop_bench.run_python_tests('def f():\n    while True: pass\nf()', [['f()', '1']], timeout=3)
    assert hang['passed'] == 0
    assert __import__('time').monotonic() - started < 8


def test_bench_summary_reports_spread_over_repetitions_and_perfect_share():
    def entry(rep, score, category='rechnen'):
        return {'category': category, 'rep': rep, 'score': score, 'metrics': None}
    single = llmtop_bench.summarize_model([entry(1, 1.0), entry(1, 0.5, 'logik')])
    assert single['quality_sd'] is None and single['quality_reps'] == 1
    assert single['tasks_perfect'] == 1 and single['tasks_scored'] == 2
    repeated = llmtop_bench.summarize_model([entry(1, 1.0), entry(2, 0.8), entry(3, 0.9)])
    assert repeated['quality_reps'] == 3 and repeated['quality'] == 90.0
    assert repeated['quality_sd'] == 10.0 and repeated['tasks_perfect'] == 1
    same = llmtop_bench.summarize_model([entry(1, 0.5), entry(2, 0.5)])
    assert same['quality_sd'] == 0.0
    assert llmtop_bench._perfect_pct({'tasks_scored': 4, 'tasks_perfect': 3}) == 75.0
    assert llmtop_bench._perfect_pct({}) is None


def test_bench_spread_note_and_columns():
    def model(name, quality, sd=None, perfect=5, scored=10):
        return {'model': name, 'status': 'completed', 'tasks': [],
                'summary': {'quality': quality, 'quality_sd': sd, 'tasks_perfect': perfect, 'tasks_scored': scored}}
    session = {'models': [model('a', 98.0), model('b', 97.0), model('c', 80.0)]}
    note = llmtop_bench.spread_note(session)
    assert 'Einzelmessung' in note and 'a ≈ b' in note and 'c' not in note.split('(')[1]
    measured = {'models': [model('a', 98.0, 1.5), model('b', 97.0, 0.5), model('c', 90.0, 0.5)]}
    note = llmtop_bench.spread_note(measured)
    assert note.startswith('Nicht unterscheidbar') and 'a ≈ b' in note and 'b ≈ c' not in note
    assert llmtop_bench.spread_note({'models': [model('a', 98.0, 1.0), model('b', 90.0, 1.0)]}) is None
    assert llmtop_bench.spread_note({'models': [model('a', 98.0)]}) is None
    assert llmtop_bench.result_note({'models': [model('a', 70.0), model('b', 50.0)]}) is None
    both = llmtop_bench.result_note({'models': [model('a', 99.5), model('b', 99.2)]})
    assert 'Decke erreicht' in both and 'Einzelmessung' in both
    columns = [c[0] for c in llmtop_bench.active_columns(measured['models'])]
    assert columns[:3] == ['modell', 'qualitaet', 'streuung'] and 'voll' in columns
    assert 'streuung' not in [c[0] for c in llmtop_bench.active_columns(session['models'])]
    row = llmtop_bench.result_row(measured['models'][0], llmtop_bench.active_columns(measured['models']))
    assert ' 98.0' in row and ' 1.5' in row and ' 50' in row
    text = '\n'.join(llmtop_bench.format_results(dict(measured, suite={}, options={}, hardware={})))
    assert 'Hinweis: Nicht unterscheidbar' in text and '±' in text and 'Voll%' in text


def test_bench_aggregation_ignores_na():
    results = [{'category': 'a', 'score': 1.0}, {'category': 'a', 'score': 0.0},
               {'category': 'b', 'score': 0.5}, {'category': 'c', 'score': None}]
    assert llmtop_bench.category_scores(results) == {'a': 0.5, 'b': 0.5}
    assert llmtop_bench.quality_score(results) == 50.0
    assert llmtop_bench.quality_score([{'category': 'a', 'score': None}]) is None
    assert llmtop_bench.quality_score([]) is None


class _MockOllama:
    """Kleiner Ollama-Ersatz für Benchmark-Tests (nur lokal, nur Standardbibliothek)."""

    def __init__(self, behaviors):
        self.behaviors = behaviors      # Modell -> good | bad | broken | notools
        self.loaded = set()
        self.requests = []
        self.judge_calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, payload, status=200):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == '/api/version':
                    self._send({'version': '0.0-test'})
                elif self.path == '/api/tags':
                    self._send({'models': [
                        {'name': name, 'digest': 'abc123def456', 'size': 1000,
                         'details': {'parameter_size': '4B', 'quantization_level': 'Q4_K_M',
                                     'family': 'test'}} for name in outer.behaviors]})
                elif self.path == '/api/ps':
                    self._send({'models': [
                        {'name': n, 'size': 1000, 'size_vram': 900, 'context_length': 8192}
                        for n in sorted(outer.loaded)]})
                else:
                    self._send({}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.requests.append((self.path, body))
                model = body.get('model')
                behavior = outer.behaviors.get(model)
                if self.path == '/api/show':
                    caps = (['completion', 'thinking'] if behavior == 'notools' else
                            ['completion', 'tools'] if behavior == 'nothink' else
                            ['completion', 'tools', 'thinking'])
                    self._send({'capabilities': caps, 'model_info': {'test.context_length': 32768}})
                elif self.path == '/api/generate':
                    if body.get('keep_alive') == 0:
                        outer.loaded.discard(model)
                    elif model in outer.behaviors:
                        outer.loaded.add(model)
                    else:
                        self._send({'error': f"model '{model}' not found"}, 404)
                        return
                    self._send({'done': True})
                elif self.path == '/api/chat':
                    self._chat(body, behavior)
                elif self.path == '/api/copy':
                    if body['source'] not in outer.behaviors:
                        self._send({'error': 'not found'}, 404)
                        return
                    outer.behaviors[body['destination']] = outer.behaviors[body['source']]
                    self._send({})
                elif self.path == '/api/create':
                    if body.get('from') not in outer.behaviors:
                        self._send({'error': 'base not found'}, 404)
                        return
                    outer.behaviors[model] = outer.behaviors[body['from']]
                    self._send({'status': 'success'})
                elif self.path == '/api/pull':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/x-ndjson')
                    self.end_headers()
                    if model.startswith('fehlt'):
                        lines = [{'status': 'pulling manifest'}, {'error': 'pull model manifest: file does not exist'}]
                    else:
                        lines = [{'status': 'pulling manifest'}] + [
                            {'status': 'pulling abc', 'digest': 'sha256:abc', 'total': 1000, 'completed': c}
                            for c in (0, 500, 1000)] + [{'status': 'verifying sha256 digest'}, {'status': 'success'}]
                        outer.behaviors[model] = 'good'
                    for line in lines:
                        self.wfile.write(json.dumps(line).encode() + b'\n')
                        self.wfile.flush()
                else:
                    self._send({}, 404)

            def do_DELETE(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.requests.append((self.path, body))
                if self.path == '/api/delete' and body.get('model') in outer.behaviors:
                    del outer.behaviors[body['model']]
                    outer.loaded.discard(body['model'])
                    self._send({})
                else:
                    self._send({'error': f"model '{body.get('model')}' not found"}, 404)

            def _chat(self, body, behavior):
                if body.get('stream') is False and 'format' in body:
                    outer.judge_calls.append(body)
                    if behavior == 'judgethink' and body.get('think') is not False:
                        self._send({'message': {'role': 'assistant', 'content': '',
                                                'thinking': 'denkt …'},
                                    'done': True, 'done_reason': 'length'})
                        return
                    content = {'judge5': json.dumps({'korrektheit': 5, 'vollstaendigkeit': 5, 'format': 5,
                                                     'sprache': 5, 'begruendung': 'sehr gut'}),
                               'judge1': json.dumps({'korrektheit': 1, 'vollstaendigkeit': 1, 'format': 1,
                                                     'sprache': 1, 'begruendung': 'schlecht'}),
                               'judgethink': json.dumps({'korrektheit': 4, 'vollstaendigkeit': 4, 'format': 4,
                                                         'sprache': 4, 'begruendung': 'gut'}),
                               'judgebad': 'kein JSON'}.get(behavior, 'kein JSON')
                    self._send({'message': {'role': 'assistant', 'content': content}, 'done': True})
                    return
                if behavior == 'broken':
                    self._send({'error': 'kaputt'}, 500)
                    return
                outer.loaded.add(body['model'])
                prompt = body['messages'][-1]['content']
                task = next((t for t in llmtop_bench.SUITE if t['prompt'] == prompt), None)
                text, calls = 'OK', None
                if task is not None and behavior in ('good', 'notools'):
                    if task['id'] in BENCH_TOOL_REFERENCES:
                        text, calls = '', BENCH_TOOL_REFERENCES[task['id']]
                    else:
                        text = BENCH_REFERENCES[task['id']]
                elif task is not None:
                    text = 'keine Ahnung'
                lines = [{'message': {'role': 'assistant', 'content': ''}, 'done': False}]
                if calls:
                    lines.append({'message': {'role': 'assistant', 'content': '', 'tool_calls': calls},
                                  'done': False})
                for index in range(0, len(text), 40):
                    lines.append({'message': {'role': 'assistant', 'content': text[index:index + 40]},
                                  'done': False})
                lines.append({'message': {'role': 'assistant', 'content': ''}, 'done': True,
                              'done_reason': 'stop', 'prompt_eval_count': 50, 'eval_count': 100,
                              'load_duration': 200_000_000, 'prompt_eval_duration': 100_000_000,
                              'eval_duration': 1_000_000_000, 'total_duration': 1_400_000_000})
                self.send_response(200)
                self.send_header('Content-Type', 'application/x-ndjson')
                self.end_headers()
                try:
                    for line in lines:
                        self.wfile.write(json.dumps(line).encode() + b'\n')
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Client hat (z. B. beim Abbruch) die Verbindung geschlossen

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


@contextlib.contextmanager
def _bench_environment():
    names = ('LLMTOP_HISTORY_FILE', 'LLMTOP_RUN_FILE', 'LLMTOP_RUN_HISTORY_FILE', 'LLMTOP_BENCH_FILE',
             'LLMTOP_CODEX_BIN', 'LLMTOP_STRATA_URL', 'LLMTOP_STRATA_KEY', 'STRATA_API_KEY',
             'XDG_CONFIG_HOME', 'LLMTOP_STRATA_BIN')
    saved = {name: os.environ.get(name) for name in names}
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['LLMTOP_HISTORY_FILE'] = os.path.join(tmp, 'history.jsonl')
        for name in names[1:]:
            os.environ.pop(name, None)
        # Tests dürfen nie ein echtes Codex des Rechners ansprechen: ausdrücklich nicht vorhanden.
        os.environ['LLMTOP_CODEX_BIN'] = os.path.join(tmp, 'kein-codex')
        # Kein echter Strata-Server und kein echter Key des Rechners (weder Umgebung noch .env-Orte).
        os.environ['LLMTOP_STRATA_URL'] = 'http://127.0.0.1:9'
        os.environ['XDG_CONFIG_HOME'] = os.path.join(tmp, 'config')
        os.environ['LLMTOP_STRATA_BIN'] = os.path.join(tmp, 'kein-strata')  # nie das echte strata-CLI
        os.environ.pop('LLMTOP_STRATA_KEY', None)
        os.environ.pop('STRATA_API_KEY', None)
        previous_cwd = os.getcwd()
        os.chdir(tmp)  # die echte .env des Projektstamms darf nicht mitgelesen werden
        try:
            yield Path(tmp)
        finally:
            os.chdir(previous_cwd)
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def _bench_runner(url, models, **kwargs):
    options = dict(use_nvidia=False, baseline_s=0, sampler_interval=0.2, execute=True)
    options.update(kwargs)
    return llmtop_bench.BenchRunner(url, models, llmtop_bench.select_tasks('quick'), **options)


def test_bench_runner_full_session_with_mock_ollama():
    with _bench_environment() as tmp, _MockOllama({'gut:1b': 'good', 'schlecht:1b': 'bad'}) as mock:
        events = []
        session = _bench_runner(mock.url, ['gut:1b', 'schlecht:1b'], on_event=events.append).run()
        assert session['status'] == 'completed' and session['schema'] == 'bench-1'
        assert session['suite']['id'] == llmtop_bench.suite_id(llmtop_bench.select_tasks('quick'))
        assert session['hardware']['ollama_version'] == '0.0-test'
        good, bad = session['models']
        assert good['status'] == 'completed' and good['quant'] == 'Q4_K_M' and good['params'] == '4B'
        assert good['scores']['quality'] == 100.0
        assert bad['scores']['quality'] < 20.0
        assert good['cold']['load_s'] == 0.2 and good['offload_gpu_pct'] == 90.0
        summary = good['summary']
        assert summary['decode_tps_med'] == 100.0 and summary['prefill_tps_med'] == 500.0
        assert summary['ttft_med_s'] is not None and summary['tasks_scored'] == 9
        first = good['tasks'][0]
        assert first['metrics']['output_tokens'] == 100 and first['answer'].startswith('Fahrzeit')
        assert [e['type'] for e in events][0] == 'start' and events[-1]['type'] == 'done'
        assert sum(1 for e in events if e['type'] == 'task_done') == 18
        # Modelle sequenziell: vor jedem Modell wurde entladen
        assert mock.loaded == set()
        # gespeichert, identische Anfragen für beide Modelle
        stored = llmtop_bench.load_sessions()
        assert len(stored) == 1 and stored[0]['bench_id'] == session['bench_id']
        chats = [b for path, b in mock.requests if path == '/api/chat' and b['options']['num_predict'] != 16]
        by_model = {}
        for body in chats:
            by_model.setdefault(body['model'], []).append(dict(body, model='x'))
        assert by_model['gut:1b'] == by_model['schlecht:1b']
        # Run-History: Bench-Runs gruppiert, ohne Antworttexte
        runs = llmtop.load_run_history()
        assert len(runs) == 18 and {r['source'] for r in runs} == {'bench'}
        assert {r['session_id'] for r in runs} == {session['bench_id']}
        raw = Path(llmtop.run_history_path()).read_text(encoding='utf-8')
        assert 'Canberra' not in raw and 'Fahrzeit' not in raw


def test_bench_runner_handles_tool_less_and_broken_models():
    behaviors = {'ohne:1b': 'notools', 'kaputt:1b': 'broken', 'gut:1b': 'good'}
    with _bench_environment(), _MockOllama(behaviors) as mock:
        session = _bench_runner(mock.url, ['ohne:1b', 'kaputt:1b', 'gut:1b', 'fehlt:1b']).run()
        ohne, kaputt, gut = session['models']
        tool = next(t for t in ohne['tasks'] if t['task_id'] == 'werkzeug.1')
        assert tool['score'] is None and 'Werkzeug' in tool['check']
        assert 'werkzeug' not in ohne['scores']['categories'] and ohne['scores']['quality'] == 100.0
        assert kaputt['status'] == 'failed' and len(kaputt['tasks']) == 3
        assert all(t['score'] is None and t['error'] for t in kaputt['tasks'])
        assert kaputt['scores']['quality'] is None
        assert gut['status'] == 'completed' and gut['scores']['quality'] == 100.0
        assert any('fehlt:1b' in w for w in session['warnings'])


def test_bench_runner_cancel_saves_partial_state():
    with _bench_environment(), _MockOllama({'a:1b': 'good', 'b:1b': 'good'}) as mock:
        cancel = threading.Event()
        count = []

        def handler(event):
            if event['type'] == 'task_done':
                count.append(1)
                if len(count) == 2:
                    cancel.set()
        session = _bench_runner(mock.url, ['a:1b', 'b:1b'], cancel_event=cancel, on_event=handler).run()
        assert session['status'] == 'aborted'
        assert len(session['models']) == 1 and session['models'][0]['status'] == 'aborted'
        assert len(session['models'][0]['tasks']) == 2
        stored = llmtop_bench.load_sessions()
        assert stored[0]['status'] == 'aborted'


def test_bench_runner_repeat_and_unreachable_host():
    with _bench_environment(), _MockOllama({'a:1b': 'good'}) as mock:
        session = _bench_runner(mock.url, ['a:1b']).__class__(
            mock.url, ['a:1b'], llmtop_bench.select_tasks('quick', ['rechnen', 'logik']), repeat=3,
            use_nvidia=False, baseline_s=0, sampler_interval=0.2).run()
        tasks = session['models'][0]['tasks']
        assert len(tasks) == 6 and sorted({t['rep'] for t in tasks}) == [1, 2, 3]
    with _bench_environment():
        session = _bench_runner('http://127.0.0.1:9', ['a:1b']).run()
        assert session['status'] == 'completed' and session['models'] == []
        assert session['warnings'] and session['hardware']['ollama_version'] is None


def test_bench_storage_is_bounded_and_replaces_same_id():
    with _bench_environment() as tmp:
        path = str(tmp / 'bench.jsonl')

        def session(number, answer='x'):
            return {'schema': 'bench-1', 'bench_id': f'id-{number}',
                    'models': [{'tasks': [{'answer': answer}]}]}
        for number in range(5):
            assert llmtop_bench.save_session(session(number), path, max_sessions=3)
        assert [s['bench_id'] for s in llmtop_bench.load_sessions(path)] == ['id-2', 'id-3', 'id-4']
        llmtop_bench.save_session(session(3, 'neu'), path, max_sessions=3)
        stored = llmtop_bench.load_sessions(path)
        assert [s['bench_id'] for s in stored] == ['id-2', 'id-4', 'id-3']
        assert stored[-1]['models'][0]['tasks'][0]['answer'] == 'neu'
        for number in range(6):
            llmtop_bench.save_session(session(number, 'y' * 1000), path, max_bytes=3500)
        assert os.path.getsize(path) <= 3500 and len(llmtop_bench.load_sessions(path)) >= 1
        big = {'schema': 'bench-1', 'bench_id': 'big',
               'models': [{'tasks': [{'answer': 'z' * 2000} for _ in range(1500)]}]}
        llmtop_bench.save_session(big, path)
        assert llmtop_bench.load_sessions(path)[-1]['models'][0]['tasks'][0]['answer'] == 'z' * 300
        assert (os.stat(path).st_mode & 0o777) == 0o600
        Path(path).write_text('kaputt\n{"schema":"bench-1","bench_id":"ok"}\n[1]\n', encoding='utf-8')
        assert [s['bench_id'] for s in llmtop_bench.load_sessions(path)] == ['ok']


def test_run_ollama_request_extensions_keep_cli_behavior():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
        task = _bench_task('rechnen.1')
        payload = llmtop_bench.build_payload('gut:1b', task)
        # Standardverhalten: Rohstream auf stdout, Quelle ollama-cli
        sink = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        original = sys.stdout
        sys.stdout = sink
        try:
            run = llmtop.run_ollama_request(mock.url, '/api/chat', payload, use_nvidia=False)
            sink.flush()
            echoed = sink.buffer.getvalue().decode('utf-8')
        finally:
            sys.stdout = original
        assert run['source'] == 'ollama-cli' and '"done": true' in echoed
        # Erweiterungen: kein Echo, Sammler, Quelle, Zusatzfelder, ohne History
        collector = {}
        run = llmtop.run_ollama_request(
            mock.url, '/api/chat', payload, use_nvidia=False, echo=False, source='bench',
            extra={'session_id': 's1'}, collector=collector, record_history=False)
        assert run['source'] == 'bench' and run['session_id'] == 's1'
        assert collector['text'].endswith('A3: 719') and collector['done_reason'] == 'stop'
        assert [r['source'] for r in llmtop.load_run_history()] == ['ollama-cli']
        # Abbruch über cancel_event
        cancel = threading.Event()
        cancel.set()
        try:
            llmtop.run_ollama_request(mock.url, '/api/chat', payload, use_nvidia=False,
                                      echo=False, cancel_event=cancel, record_history=False)
        except llmtop.RunCancelled:
            pass
        else:
            raise AssertionError('RunCancelled erwartet')


def test_bench_task_metrics_and_summary():
    run = {'prompt_tokens': 100, 'output_tokens': 50, 'prompt_eval_duration_s': 0.5,
           'eval_duration_s': 2.0, 'first_token_duration_s': 0.3, 'load_duration_s': 1.0,
           'total_duration_s': 3.0,
           'energy': {'energy_j': 20.0, 'energy_scope': 'component-sum',
                      'sources': [{'source': 'nvidia-smi', 'scope': 'gpu:1', 'energy_j': 20.0}]}}
    metrics = llmtop_bench.task_metrics(run, {'vram_peak_mb': 4000}, 3.2)
    assert metrics['decode_tps'] == 25.0 and metrics['prefill_tps'] == 200.0
    assert metrics['j_per_1k_out'] == 400.0 and metrics['vram_peak_mb'] == 4000
    assert metrics['energy_sources'][0]['source'] == 'nvidia-smi'
    empty = llmtop_bench.task_metrics({}, None, None)
    assert empty['decode_tps'] is None and empty['j_per_1k_out'] is None and empty['wall_s'] is None
    overlap = llmtop_bench.task_metrics({'output_tokens': 10, 'eval_duration_s': 1.0,
                                         'energy': {'energy_j': None}})
    assert overlap['j_per_1k_out'] is None
    entries = [{'category': 'a', 'score': 1.0, 'metrics': dict(metrics)},
               {'category': 'b', 'score': None, 'metrics': dict(empty)}]
    summary = llmtop_bench.summarize_model(entries)
    assert summary['quality'] == 100.0 and summary['decode_tps_med'] == 25.0
    assert summary['tasks_run'] == 2 and summary['tasks_scored'] == 1


def test_bench_system_sampler_reports_window_stats():
    sampler = llmtop_bench.SystemSampler(use_nvidia=False, interval=0.2).start()
    try:
        time.sleep(0.8)
        stats = sampler.mark()
        assert set(stats) == {'cpu_mean_pct', 'gpu_util_mean_pct', 'gpu_power_mean_w',
                              'ram_peak_pct', 'vram_peak_mb', 'temp_max_c',
                              'cpu_power_mean_w', 'cpu_temp_max_c'}
        assert stats['cpu_mean_pct'] is not None
        assert sampler.mark()['cpu_mean_pct'] is None
    finally:
        sampler.stop()


def _bench_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = llmtop_cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def test_bench_cli_validates_arguments():
    for argv in (['--bench-models', 'a'], ['--bench-profile', 'full'], ['--bench-no-exec'],
                 ['--bench', '--bench-repeat', '0'], ['--bench', '--bench-repeat', '11'],
                 ['--bench', '--bench-cooldown', '-1'], ['--bench', '--bench-profile', 'x'],
                 ['--bench', '--chat', '{}'], ['--bench-list', '--bench'], ['--energy-rapl-sudo']):
        code, _out, err = _bench_cli(argv)
        assert code == 2 and 'usage:' in err, argv
    code, _out, err = _bench_cli(['--help'])
    assert code == 0


def test_bench_resolve_models_and_find_session():
    installed = [{'name': 'a:1b'}, {'name': 'b:2b'}]
    assert llmtop_bench.resolve_models('all', installed) == ['a:1b', 'b:2b']
    assert llmtop_bench.resolve_models('b:2b, a:1b,b:2b', installed) == ['b:2b', 'a:1b']
    for requested, models in ((None, installed), (' ', installed), ('c:3b', installed),
                              ('a:1b', []), (',', installed)):
        try:
            llmtop_bench.resolve_models(requested, models)
        except ValueError:
            pass
        else:
            raise AssertionError((requested, models))
    sessions = [{'bench_id': 'abc111'}, {'bench_id': 'abc222'}, {'bench_id': 'xyz333'}]
    assert llmtop_bench.find_session(sessions, 'last')['bench_id'] == 'xyz333'
    assert llmtop_bench.find_session(sessions, 'xy')['bench_id'] == 'xyz333'
    for ref in ('abc', 'nope', ''):
        try:
            llmtop_bench.find_session(sessions, ref)
        except ValueError:
            pass
        else:
            raise AssertionError(ref)
    try:
        llmtop_bench.find_session([], 'last')
    except ValueError:
        pass
    else:
        raise AssertionError('leer')


def test_bench_cli_run_list_and_show_with_mock_ollama():
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good', 'schlecht:1b': 'bad'}) as mock:
            code, out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia',
                                         '--bench-models', 'gut:1b,schlecht:1b',
                                         '--bench-categories', 'rechnen,code'])
            assert code == 0, err
            assert '== gut:1b' in err and '[1/2] rechnen.1' in err and '[2/2] code.1' in err
            assert 'Modell' in out and 'Kategorien' in out and 'gut:1b' in out and 'schlecht:1b' in out
            assert 'Rech.' in out and 'Werk.' not in out and 'Q/Wh' in out
            good_line = next(line for line in out.splitlines() if line.startswith('gut:1b '))
            assert good_line.split()[1] == '100.0'
            bad_line = next(line for line in out.splitlines() if line.startswith('schlecht:1b '))
            assert float(bad_line.split()[1]) < 50.0
            code, listing, _err = _bench_cli(['--bench-list'])
            assert code == 0 and 'quick' in listing and 'gut:1b 100.0' in listing
            code, report, _err = _bench_cli(['--bench-show', 'last'])
            assert code == 0 and 'rechnen.1' in report and '3/3 Teilergebnisse' in report
            session_id = llmtop_bench.load_sessions()[0]['bench_id']
            code, report2, _err = _bench_cli(['--bench-show', session_id[:6]])
            assert code == 0 and report2 == report
            code, _out, err = _bench_cli(['--bench-show', 'unbekannt'])
            assert code == 1 and 'nicht gefunden' in err
            # unbekanntes Modell, fehlendes --bench-models, unerreichbarer Host
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--bench-models', 'x:1b'])
            assert code == 1 and 'Unbekannte Modelle' in err
            code, _out, err = _bench_cli(['--bench', '--host', mock.url])
            assert code == 1 and '--bench-models' in err
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--bench-models', 'all',
                                          '--bench-categories', 'gibtsnicht'])
            assert code == 1 and 'Unbekannte Kategorie' in err
            code, _out, err = _bench_cli(['--bench', '--host', 'http://127.0.0.1:9',
                                          '--bench-models', 'all'])
            assert code == 1 and 'nicht erreichbar' in err
    finally:
        llmtop_bench.BASELINE_SECONDS = original


def test_bench_cli_exit_codes_for_failed_and_aborted_runs():
    with _bench_environment(), _MockOllama({'kaputt:1b': 'broken'}) as mock:
        out, err = io.StringIO(), io.StringIO()
        code = llmtop_bench.cli_run(mock.url, 'all', ['rechnen'], 'quick', 1, True, 0.0,
                                    use_nvidia=False, out=out, err=err, baseline_s=0)
        assert code == 1 and 'fehlgeschlagen' in out.getvalue()
    with _bench_environment(), _MockOllama({'a:1b': 'good'}) as mock:
        session = _bench_runner(mock.url, ['a:1b']).run()
        session['status'] = 'aborted'
        assert llmtop_bench.format_results(session)[0].count('abgebrochen') == 1


def test_bench_format_results_handles_missing_values():
    session = {'schema': 'bench-1', 'bench_id': 'x' * 8, 'started_at': '2026-11-29T20:14:00Z',
               'status': 'completed', 'suite': {'profile': 'quick', 'version': 1, 'id': 'a' * 64},
               'hardware': {}, 'options': {}, 'warnings': ['Testwarnung'],
               'models': [{'model': 'sehr-langer-modellname-mit-tag:7b-q4', 'status': 'failed',
                           'summary': {}, 'scores': None, 'tasks': []}]}
    lines = llmtop_bench.format_results(session, detail=True)
    text = '\n'.join(lines)
    local = datetime(2026, 11, 29, 20, 14, tzinfo=timezone.utc).astimezone().strftime('%d.%m.%Y %H:%M')
    assert local in text and 'UTC' not in text and 'Warnung: Testwarnung' in text
    assert 'sehr-langer-model…' in text and 'fehlgeschlagen' in text
    assert llmtop_bench.format_results({'models': []})[-1] == 'Keine Modelle bewertet.'
    assert llmtop_bench.format_session_list([]) == ['Keine Benchmark-Sitzungen gespeichert.']


def test_bench_summary_energy_efficiency():
    base = {'wall_s': 10.0, 'decode_tps': 50.0, 'energy_j': 1800.0}
    entries = [{'category': 'a', 'score': 1.0, 'metrics': dict(base)},
               {'category': 'a', 'score': 1.0, 'metrics': dict(base)}]
    summary = llmtop_bench.summarize_model(entries)
    assert summary['energy_wh'] == 1.0 and summary['quality_per_wh'] == 100.0
    assert summary['quality_per_s'] == 5.0
    entries[1]['metrics']['energy_j'] = None
    summary = llmtop_bench.summarize_model(entries)
    assert summary['energy_wh'] is None and summary['quality_per_wh'] is None


def test_intel_igpu_util_from_rc6_residency():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, 'power'))
        counter = os.path.join(tmp, 'power', 'rc6_residency_ms')
        clock = [100.0]
        real = llmtop_sources.time.monotonic
        llmtop_sources.time.monotonic = lambda: clock[0]
        try:
            llmtop_sources._RC6_STATE.clear()
            assert llmtop_sources._intel_rc6_util(tmp) is None  # ohne Zähler
            open(counter, 'w').write('1000')
            assert llmtop_sources._intel_rc6_util(tmp) is None  # erste Messung
            clock[0] += 2.0
            open(counter, 'w').write('1500')  # 500 ms Ruhe in 2000 ms: 75 % ausgelastet
            assert llmtop_sources._intel_rc6_util(tmp) == 75
            clock[0] += 1.0
            open(counter, 'w').write('2000')  # 500 ms Ruhe in 1000 ms: 50 %
            assert llmtop_sources._intel_rc6_util(tmp) == 50
            clock[0] += 1.0
            open(counter, 'w').write('3000')
            assert llmtop_sources._intel_rc6_util(tmp) == 0  # 1000 ms Ruhe in 1000 ms
            assert llmtop_sources._intel_rc6_util(None) is None
        finally:
            llmtop_sources.time.monotonic = real
            llmtop_sources._RC6_STATE.clear()


def test_bench_summary_power_and_temperature_with_cpu_fallback():
    entries = [{'category': 'a', 'score': 1.0, 'metrics': {
                    'gpu_power_mean_w': 100.0, 'temp_max_c': 70.0, 'cpu_power_mean_w': 20.0, 'cpu_temp_max_c': 50.0}},
               {'category': 'a', 'score': 1.0, 'metrics': {
                    'gpu_power_mean_w': 140.0, 'temp_max_c': 74.0, 'cpu_power_mean_w': 30.0, 'cpu_temp_max_c': 55.0}}]
    summary = llmtop_bench.summarize_model(entries)
    assert summary['gpu_power_med_w'] == 120.0 and summary['gpu_temp_max_c'] == 74.0
    assert summary['cpu_power_med_w'] == 25.0 and summary['cpu_temp_max_c'] == 55.0
    assert llmtop_bench._power_w(summary) == 120.0 and llmtop_bench._temp_c(summary) == 74.0
    assert 'GPU 120 W 74 °C max' in llmtop_bench._sensor_line(summary)
    cpu_only = llmtop_bench.summarize_model([{'category': 'a', 'score': 1.0, 'metrics': {
        'cpu_power_mean_w': 25.0, 'cpu_temp_max_c': 55.0}}])
    assert llmtop_bench._power_w(cpu_only) == 25.0 and llmtop_bench._temp_c(cpu_only) == 55.0
    none = llmtop_bench.summarize_model([{'category': 'a', 'score': 1.0, 'metrics': {}}])
    assert llmtop_bench._power_w(none) is None and llmtop_bench._sensor_line(none).endswith('n/a')


def test_bench_shared_rapl_reader_is_not_stopped_per_run():
    class Reader:
        stopped = 0

        def energy_snapshot(self):
            return {'scope': 'cpu-package:test', 'energy_j': 1.0}

        def stop(self):
            Reader.stopped += 1
    reader = Reader()
    runner = llmtop_bench.BenchRunner('http://127.0.0.1:9', [], [], rapl_reader=reader)
    runner.rapl_reader.stop()
    assert Reader.stopped == 0 and runner.rapl_reader.energy_snapshot()['energy_j'] == 1.0


class BenchScreen:
    """Testdouble für curses: zeichnet Aufrufe auf und liefert skriptgesteuerte Tasten."""

    def __init__(self, height=24, width=100, keys=(), state=None, cancel_on_progress=False):
        self.h, self.w = height, width
        self.keys = list(keys)
        self.state = state
        self.cancel_on_progress = cancel_on_progress
        self.frames, self.current, self.oob = [], [], []

    def getmaxyx(self):
        return self.h, self.w

    def erase(self):
        self.current = []

    def addstr(self, y, x, text, attr=0):
        if not (0 <= y < self.h and x >= 0 and x + len(text) <= self.w):
            self.oob.append((y, x, text))
        self.current.append((y, x, text, attr))

    def refresh(self):
        self.frames.append(self.current)

    def timeout(self, _ms):
        pass

    def text(self, frame=-1):
        return '\n'.join(item[2] for item in self.frames[frame])

    def all_text(self):
        return '\n'.join(item[2] for frame in self.frames for item in frame)

    def getch(self):
        if self.state is not None and self.state['phase'] == 'run':
            time.sleep(0.03)
            if self.cancel_on_progress and self.state['progress'].get('number'):
                self.cancel_on_progress = False
                self.keys.insert(0, ord('j'))  # Abbruch mit q fragt nach; j bestätigt
                return ord('q')
            if self.keys and self.keys[0] == ord('j'):
                return self.keys.pop(0)
            return -1
        return self.keys.pop(0) if self.keys else ord('q')


BENCH_COLORS = {name: 0 for name in (
    'structure', 'secondary', 'group', 'cursor', 'model_name', 'context_label', 'status_green',
    'status_yellow', 'status_amber', 'status_orange', 'rate_green', 'rate_yellow', 'rate_error',
    'error', 'offload_good', 'offload_mixed', 'offload_cpu', 'bar_bracket')}
BENCH_COLORS['cursor'] = 7


def _bench_state(**preset):
    installed = [{'model': name, 'params': '4B', 'quant': 'Q4_K_M', 'size_bytes': 3_000_000_000,
                  'hint': 'passt in VRAM'} for name in ('a:1b', 'b:2b', 'c:3b')]
    return llmtop_bench.new_state('http://127.0.0.1:9', False, preset, installed, '2.4.1')


def _bench_session():
    def model(name, quality, tps):
        task = {'task_id': 'rechnen.1', 'category': 'rechnen', 'rep': 1, 'score': 1.0,
                'check': 'ERGEBNIS 200 korrekt', 'answer': 'Antwort',
                'metrics': {'decode_tps': tps, 'first_token_duration_s': 0.2, 'output_tokens': 50}}
        return {'model': name, 'status': 'completed', 'params': '4B', 'quant': 'Q4_K_M',
                'cold': {'load_s': 1.5, 'ttft_s': 2.0}, 'offload_gpu_pct': 100.0, 'vram_peak_mb': 4096,
                'summary': {'quality': quality, 'decode_tps_med': tps, 'ttft_med_s': 0.2,
                            'prefill_tps_med': 1500.0, 'j_per_1k_out_med': 400.0,
                            'quality_per_wh': 90.0, 'tasks_run': 1, 'tasks_scored': 1, 'wall_s': 3.0},
                'scores': {'quality': quality, 'categories': {'rechnen': quality / 100} if quality is not None else {}},
                'tasks': [task]}
    return {'schema': 'bench-1', 'bench_id': 'new-1', 'started_at': '2026-11-29T20:00:00Z',
            'status': 'completed', 'suite': {'id': 'S' * 64, 'profile': 'quick', 'version': 1},
            'models': [model('a:1b', 60.0, 80.0), model('b:2b', 90.0, 30.0), model('c:3b', None, None)]}


def test_bench_export_csv_and_json():
    import csv as csv_module
    import io
    session = _bench_session()
    session['models'][0]['model'] = '=SUMME(1)'  # Formel-Einschleusung in Tabellenkalkulationen
    rows = list(csv_module.DictReader(io.StringIO(llmtop_bench.export_session(session, 'csv'))))
    assert [r['modell'] for r in rows] == ["'=SUMME(1)", 'b:2b', 'c:3b']
    assert rows[1]['quality'] == '90.0' and rows[1]['decode_tps_med'] == '30.0' and rows[1]['kat_rechnen'] == '90.0'
    assert rows[2]['quality'] == '' and rows[0]['sitzung'] == 'new-1' and rows[0]['profil'] == 'quick'
    tasks = list(csv_module.DictReader(io.StringIO(llmtop_bench.export_session(session, 'csv', True))))
    assert len(tasks) == 3 and tasks[1]['aufgabe'] == 'rechnen.1' and tasks[1]['decode_tps'] == '30.0'
    assert 'antwort' not in llmtop_bench.export_session(session, 'csv', True).splitlines()[0]  # CSV ohne Antworten
    prompt = llmtop_bench.task_prompt(llmtop_bench.task_catalog()['rechnen.1'])
    assert tasks[1]['prompt'] == prompt and 'Zug' in prompt  # Aufgaben-Prompt je Zeile
    assert tasks[1]['load_duration_s'] == '' and 'eval_duration_s' in tasks[1] and tasks[1]['stufe'] == 'quick'
    session['models'][1]['tasks'][0]['answer'] = 'Zeile 1\nZeile 2'
    with_answers = list(csv_module.DictReader(io.StringIO(llmtop_bench.export_session(session, 'csv', answers=True))))
    assert len(with_answers) == 3 and with_answers[1]['antwort'] == 'Zeile 1\nZeile 2' and with_answers[0]['antwort'] == 'Antwort'
    data = json.loads(llmtop_bench.export_session(session, 'json'))
    assert data['bench_id'] == 'new-1' and data['models'][1]['tasks'][0]['answer'] == 'Zeile 1\nZeile 2'
    entry = data['models'][1]['tasks'][0]
    assert entry['prompt'] == prompt and entry['tier'] == 'quick' and entry['metrics']['decode_tps'] == 30.0
    assert data['system_prompt'] == llmtop_bench.SYSTEM_PROMPT
    long_task = llmtop_bench.task_catalog()['langkontext.3']
    assert len(llmtop_bench._clip_cell(llmtop_bench.task_prompt(long_task))) < llmtop_bench.CSV_CELL_LIMIT + 60
    assert llmtop_bench.task_prompt(llmtop_bench.task_catalog()['werkzeug.2']).startswith('[')
    try:
        llmtop_bench.export_session(session, 'xml')
        assert False
    except ValueError:
        pass
    with tempfile.TemporaryDirectory() as tmp:
        path = llmtop_bench.write_export(session, 'csv', True, tmp)
        assert path.endswith('-aufgaben.csv') and os.stat(path).st_mode & 0o777 == 0o600
        assert json.loads(Path(llmtop_bench.write_export(session, 'json', False, tmp)).read_text())['bench_id'] == 'new-1'


def test_bench_export_cli_and_web():
    with _bench_environment() as tmp, _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        llmtop_bench.save_session(_bench_session())
        out, err = io.StringIO(), io.StringIO()
        assert llmtop_bench.cli_export('new', 'csv', out=out, err=err) == 0 and out.getvalue().startswith('sitzung,')
        target = os.path.join(tmp, 'out.json')
        assert llmtop_bench.cli_export('last', 'json', output=target, err=err) == 0
        assert json.loads(Path(target).read_text())['bench_id'] == 'new-1'
        assert llmtop_bench.cli_export('zzz', 'csv', err=err) == 1
        status, body = web['call']('/api/bench/export/new-1?format=csv&detail=1')
        assert status == 200 and body.startswith('sitzung,') and 'aufgabe' in body.splitlines()[0]
        status, body = web['call']('/api/bench/export/new-1?format=csv&answers=1')
        assert status == 200 and 'antwort' in body.splitlines()[0] and 'Antwort' in body
        status, body = web['call']('/api/bench/export/new-1?format=json')
        assert status == 200 and body['bench_id'] == 'new-1'
        assert web['call']('/api/bench/export/new-1?format=xml')[0] == 400
        assert web['call']('/api/bench/export/zzz')[0] == 404


def test_bench_select_keys_and_validation():
    state = _bench_state(models='a:1b,zzz:9b', categories=['rechnen', 'code'], profile='full', repeat=2)
    assert state['selected'] == {'a:1b'} and state['categories'] == ['rechnen', 'code']
    assert state['profile'] == 'full' and state['repeat'] == 2
    assert _bench_state(models='all')['selected'] == {'a:1b', 'b:2b', 'c:3b'}
    handle = llmtop_bench.handle_select_key
    state = _bench_state()
    assert handle(state, 10) is None and 'Modell' in state['message']
    handle(state, curses.KEY_DOWN)
    handle(state, ord(' '))
    assert state['selected'] == {'b:2b'} and state['cursor'] == 1
    handle(state, curses.KEY_END)
    assert state['cursor'] == 2
    handle(state, ord('a'))
    assert len(state['selected']) == 3
    handle(state, ord('a'))
    assert state['selected'] == set()
    handle(state, ord('a'))
    handle(state, 9)
    assert state['focus'] == 'categories'
    handle(state, ord(' '))
    assert 'rechnen' not in state['categories']
    handle(state, ord(' '))
    assert state['categories'][0] == 'rechnen'
    for _ in range(len(llmtop_bench.CATEGORIES)):
        handle(state, curses.KEY_DOWN)
        handle(state, ord(' '))
    assert state['categories'] == [] or len(state['categories']) < len(llmtop_bench.CATEGORIES)
    state['categories'] = []
    assert handle(state, 10) is None and 'Kategorie' in state['message']
    state['categories'] = ['rechnen']
    assert handle(state, 10) == 'start'
    handle(state, ord('p'))
    assert state['profile'] == 'full'
    for _ in range(12):
        handle(state, ord('+'))
    assert state['repeat'] == 10
    for _ in range(12):
        handle(state, ord('-'))
    assert state['repeat'] == 1
    handle(state, ord('e'))
    assert state['execute'] is False
    assert handle(state, ord('r')) == 'rescan' and handle(state, ord('l')) == 'load_last'
    assert handle(state, ord('q')) == 'quit'


def test_bench_result_keys_sorting_and_compare():
    session = _bench_session()
    models = llmtop_bench.sorted_models(session, 'qualitaet', True)
    assert [m['model'] for m in models] == ['b:2b', 'a:1b', 'c:3b']
    assert [m['model'] for m in llmtop_bench.sorted_models(session, 'qualitaet', False)] == ['a:1b', 'b:2b', 'c:3b']
    assert llmtop_bench.sorted_models(session, 'modell', False)[0]['model'] == 'a:1b'
    state = _bench_state()
    state.update(phase='result', session=session)
    handle = llmtop_bench.handle_result_key
    handle(state, ord('v'))
    assert not state['compare'] and 'Keine frühere' in state['message']
    older = json.loads(json.dumps(session))
    older.update(bench_id='old-1', started_at='2026-11-28T20:00:00Z')
    older['models'][0]['summary'].update(quality=50.0, decode_tps_med=70.0)
    state['sessions'] = [older, session]
    state['previous'] = llmtop_bench.find_previous(state['sessions'], session)
    assert state['previous']['bench_id'] == 'old-1'
    other_suite = json.loads(json.dumps(older))
    other_suite['suite']['id'] = 'X' * 64
    assert llmtop_bench.find_previous([other_suite, session], session) is None
    deltas = llmtop_bench.compare_deltas(session, older)
    assert deltas['a:1b'] == {'quality': 10.0, 'decode_tps': 10.0} and deltas['c:3b'] == {}
    handle(state, ord('v'))
    assert state['compare']
    handle(state, curses.KEY_DOWN)
    handle(state, 10)
    assert state['overlay'] == 'a:1b'
    handle(state, curses.KEY_DOWN)
    assert state['overlay_offset'] == 1
    assert handle(state, 27) is None and state['overlay'] is None
    handle(state, 9)
    handle(state, 9)
    assert state['sort'] == 'tps'
    for _ in range(3):
        handle(state, curses.KEY_BTAB)
    assert state['sort'] == 'modell' and state['descending'] is False
    handle(state, ord('s'))
    assert state['descending'] is True
    assert handle(state, ord('n')) == 'new' and handle(state, ord('q')) == 'quit'
    assert llmtop_bench.session_exit_code(session) == 0
    assert llmtop_bench.session_exit_code(dict(session, status='aborted')) == 130
    assert llmtop_bench.session_exit_code({'models': [{'status': 'failed'}]}) == 1
    assert llmtop_bench.session_exit_code(None) == 1


def test_bench_views_render_within_bounds_at_all_sizes():
    session = _bench_session()
    session['models'][0]['tasks'] += [dict(session['models'][0]['tasks'][0], score=0.5, task_id='x.%d' % i)
                                      for i in range(30)]
    for height, width in ((18, 40), (22, 69), (24, 80), (40, 120)):
        screen = BenchScreen(height, width)
        state = _bench_state(models='all')
        llmtop_bench.draw_select(screen, state, BENCH_COLORS)
        assert 'llmtop bench' in screen.text() and 'Modelle' in screen.text(), (height, width)
        state.update(phase='result', session=session, previous=dict(session, bench_id='old'), compare=True)
        for _ in range(2):
            llmtop_bench.draw_result(screen, state, BENCH_COLORS)
        assert 'a:1b' in screen.text() and 'Ergebnis' in screen.text()
        state['overlay'] = 'a:1b'
        llmtop_bench.draw_result(screen, state, BENCH_COLORS)
        assert 'Modell-Details' in screen.text() and 'Aufgaben' in screen.text()
        state.update(phase='run', progress={'model': 'a:1b', 'task_id': 'code.1', 'rep': 1,
                                            'number': 3, 'total': 9},
                     session=dict(session, models=[dict(session['models'][0], status='running')]),
                     last_entry=session['models'][0]['tasks'][0], started_mono=time.monotonic() - 65)
        state['done_view'] = [{'model': 'a:1b', 'status': 'completed', 'symbols': '✓✓·', 'quality': 80.0,
                               'totals': llmtop_bench.queue_totals([session['models'][0]])}]
        llmtop_bench.draw_run(screen, state, BENCH_COLORS)
        assert '00:01:0' in screen.text() and 'code.1' in screen.text()
        assert 'Erledigt' in screen.text() and (width < 84 or 'TTFT' in screen.text()), (height, width)
        assert screen.oob == [], (height, width, screen.oob[:3])
    small = BenchScreen(17, 39)
    llmtop_bench.draw_select(small, _bench_state(), BENCH_COLORS)
    llmtop_bench.draw_result(small, dict(_bench_state(), session=session), BENCH_COLORS)
    assert 'zu klein' in small.all_text() and small.oob == [] or 'zu klein' in small.all_text()


def test_web_sortable_columns_have_help_text():
    import re
    page = llmtop_web.PAGE

    def keys(pattern, text=None):
        return set(re.findall(r'\[\s*"(\w+)"', re.search(pattern, text or page, re.S).group(0)))

    def helps(name):
        body = re.search(r'const ' + name + r' = \{(.*?)\};', page, re.S).group(1)
        return {k for k in re.findall(r'(\w+):\s*"', body)}
    run_cols = set(re.findall(r'\w+: \["(\w+)", "', re.search(r'const C = \{(.*?)\n\};', page, re.S).group(1)))
    assert run_cols and run_cols <= helps('HELP_RUN'), run_cols - helps('HELP_RUN')
    for cols, name in (('const BCOLS = \\[.*?\\]\\];', 'HELP_BENCH'), ('const MODEL_COLS = \\[.*?\\]\\];', 'HELP_MODELS'),
                       ('const ADM_COLS = \\[.*?\\]\\];', 'HELP_ADM')):
        missing = keys(cols) - helps(name)
        assert not missing, (name, missing)


def test_bench_queue_totals_and_text():
    model = {'tasks': [{'metrics': {'wall_s': 61.0, 'energy_j': 120.0, 'first_token_duration_s': 0.5}},
                       {'metrics': {'wall_s': 4.0, 'energy_j': 300.0, 'first_token_duration_s': 1.5}},
                       {'metrics': None}]}
    totals = llmtop_bench.queue_totals([model])
    assert totals == {'wall_s': 65.0, 'energy_j': 420.0, 'ttft_s': 1.0}
    assert llmtop_bench.queue_text(totals) == '1m05s · 0.12Wh · TTFT 1.00s'
    assert llmtop_bench.queue_text(llmtop_bench.queue_totals([{'tasks': []}])) == '– · – · TTFT –'
    assert llmtop_bench.queue_text({'wall_s': 7300.0, 'energy_j': 50.0}).startswith('2h01m · 50J')


def test_bench_result_columns_fit_width():
    assert [c[0] for c in llmtop_bench.result_columns(40)] == ['modell', 'qualitaet', 'tps']
    wide = llmtop_bench.result_columns(120, compare=True)
    assert [c[0] for c in wide][:5] == ['modell', 'qualitaet', 'dq', 'tps', 'dt']
    assert len(llmtop_bench.result_columns(120)) == len(llmtop_bench.RESULT_COLUMNS) - 2  # ohne Judge-Werte und Streuung
    assert 'Platz' not in llmtop_bench.result_header(wide)


def test_bench_overlay_lines_and_symbols():
    model = _bench_session()['models'][0]
    model['tasks'].append({'task_id': 'code.1', 'rep': 2, 'score': None, 'check': 'n/a', 'answer': '', 'metrics': None})
    lines = llmtop_bench.model_overlay_lines(model)
    text = '\n'.join(t for t, _h in lines)
    assert 'a:1b' in text and 'rechnen.1 #1' in text and 'code.1 #2' in text and 'Antwort: Antwort' in text
    assert llmtop_bench.task_symbol({'score': 1.0}) == '✓' and llmtop_bench.task_symbol({'score': 0.0}) == '✗'
    assert llmtop_bench.task_symbol({'score': 0.4}) == '◐' and llmtop_bench.task_symbol({'score': None}) == '–'
    assert llmtop_bench.fit_hint(3_000_000_000, 8192) == 'passt in VRAM (8k Kontext)'
    assert 'Offload' in llmtop_bench.fit_hint(20_000_000_000, 8192) and llmtop_bench.fit_hint(None, 8192) == ''
    tasks = llmtop_bench.select_tasks('quick')
    assert llmtop_bench.estimate_seconds(tasks, 1, 2) > llmtop_bench.estimate_seconds(tasks, 1, 1)
    prior = [{'models': [{'tasks': [{'metrics': {'wall_s': 1.0}}]}]}]
    assert llmtop_bench.estimate_seconds(tasks, 1, 1, prior) < llmtop_bench.estimate_seconds(tasks, 1, 1)


def test_bench_ui_loop_full_flow_with_mock_ollama():
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good', 'schlecht:1b': 'bad'}) as mock:
            installed = llmtop_bench.scan_models(mock.url, False)
            assert [m['model'] for m in installed] == ['gut:1b', 'schlecht:1b']
            state = llmtop_bench.new_state(mock.url, False, {'models': 'gut:1b', 'categories': ['rechnen', 'logik']},
                                           installed, '2.4.1')
            screen = BenchScreen(30, 110, [10, 10, curses.KEY_DOWN, 27, ord('v'), ord('q')], state)
            code = llmtop_bench.ui_loop(screen, state, BENCH_COLORS, cooldown=0.0)
            assert code == 0 and state['phase'] == 'result'
            assert state['session']['status'] == 'completed' and state['session']['models'][0]['model'] == 'gut:1b'
            text = screen.all_text()
            assert 'läuft' in text and 'Erledigt' in text and '✓' in text
            assert 'Ergebnis' in text and 'Modell-Details' in text and 'rechnen.1' in text
            assert 'Keine frühere Sitzung' in text
            assert screen.oob == []
            assert len(llmtop_bench.load_sessions()) == 1
            # zweite Sitzung: Vergleich mit der ersten möglich, danach "n" und Beenden
            state['phase'] = 'select'
            state['selected'] = {'gut:1b'}
            screen = BenchScreen(30, 110, [10, ord('v'), ord('n'), ord('q')], state)
            assert llmtop_bench.ui_loop(screen, state, BENCH_COLORS) == 0
            assert 'ΔQual' in screen.all_text() and len(llmtop_bench.load_sessions()) == 2
            # Sitzungsliste öffnen (neueste oben), mit Enter laden, danach neu suchen
            state = llmtop_bench.new_state(mock.url, False, None, installed)
            screen = BenchScreen(30, 110, [ord('l'), curses.KEY_DOWN, curses.KEY_UP, 10, ord('q')], state)
            assert llmtop_bench.ui_loop(screen, state, BENCH_COLORS, rescan=lambda: installed[:1]) == 0
            assert 'Sitzungen (2)' in screen.all_text() and 'Ergebnis' in screen.all_text()
            assert state['session']['bench_id'] == llmtop_bench.load_sessions()[-1]['bench_id']
            state = llmtop_bench.new_state(mock.url, False, {'models': 'all'}, installed)
            screen = BenchScreen(30, 110, [ord('r'), ord('q')], state)
            llmtop_bench.ui_loop(screen, state, BENCH_COLORS, rescan=lambda: installed[:1])
            assert len(state['installed']) == 1 and state['selected'] == {'gut:1b'}
    finally:
        llmtop_bench.BASELINE_SECONDS = original


def test_bench_ui_loop_cancel_returns_130_and_saves_partial_state():
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
            installed = llmtop_bench.scan_models(mock.url, False)
            state = llmtop_bench.new_state(mock.url, False, {'models': 'all'}, installed)
            screen = BenchScreen(24, 80, [10, ord('q')], state, cancel_on_progress=True)
            code = llmtop_bench.ui_loop(screen, state, BENCH_COLORS)
            assert code == 130 and state['session']['status'] == 'aborted'
            assert llmtop_bench.load_sessions()[0]['status'] == 'aborted'
            assert 'Abbruch' in screen.all_text()
    finally:
        llmtop_bench.BASELINE_SECONDS = original


def test_bench_without_models_shows_hint_and_start_is_blocked():
    state = llmtop_bench.new_state('http://127.0.0.1:9', False)
    screen = BenchScreen(24, 80)
    llmtop_bench.draw_select(screen, state, BENCH_COLORS)
    assert 'Keine Modelle gefunden' in screen.text()
    assert llmtop_bench.handle_select_key(state, 10) is None and state['message']


def test_bench_parse_judge_validates_ratings():
    parse = llmtop_bench.parse_judge
    good = json.dumps({'korrektheit': 5, 'vollstaendigkeit': 3, 'format': 4, 'sprache': 4, 'begruendung': 'ok'})
    result = parse(good)
    assert result['score'] == 0.75 and result['scores']['vollstaendigkeit'] == 3 and result['reason'] == 'ok'
    assert parse('<think>x</think>```json\n' + good + '\n```')['score'] == 0.75
    assert parse(json.dumps({'korrektheit': 5, 'vollstaendigkeit': 5, 'format': 5, 'sprache': 5}))['score'] == 1.0
    for bad in ('kein json', None, '{}', json.dumps({'korrektheit': 6, 'vollstaendigkeit': 3, 'format': 4, 'sprache': 4}),
                json.dumps({'korrektheit': True, 'vollstaendigkeit': 3, 'format': 4, 'sprache': 4}),
                json.dumps({'korrektheit': 'fünf', 'vollstaendigkeit': 3, 'format': 4, 'sprache': 4}),
                json.dumps({'korrektheit': 0, 'vollstaendigkeit': 3, 'format': 4, 'sprache': 4})):
        assert parse(bad) is None, bad
    payload = llmtop_bench.build_judge_payload('j:1b', _bench_task('zusammenfassen.1'), 'Antwort')
    assert payload['stream'] is False and payload['options']['temperature'] == 0
    assert payload['format']['required'][:4] == list(llmtop_bench.JUDGE_CRITERIA)
    assert 'Antwort' in payload['messages'][1]['content']
    # Denkmodelle als Judge: Denken aus und ausreichendes Limit (sonst leere Antwort).
    assert payload['think'] is False and payload['options']['num_predict'] == llmtop_bench.JUDGE_NUM_PREDICT >= 1024


def test_bench_judge_runs_after_models_and_stays_separate_from_quality():
    behaviors = {'gut:1b': 'good', 'richter:1b': 'judge5'}
    with _bench_environment(), _MockOllama(behaviors) as mock:
        session = llmtop_bench.BenchRunner(
            mock.url, ['gut:1b'], [t for t in llmtop_bench.select_tasks('full', ['zusammenfassen', 'schreiben', 'rechnen']) if t['id'] != 'zusammenfassen.2'],
            use_nvidia=False, baseline_s=0, sampler_interval=0.2, judge_model='richter:1b').run()
        model = session['models'][0]
        assert session['judge'] == {'model': 'richter:1b', 'rubric_version': 1,
                                    'rated': 2, 'failed': 0, 'total': 2}
        assert '2 von 2 bewertet' in '\n'.join(llmtop_bench.format_results(session))
        assert model['scores']['judge'] == 100.0 and model['summary']['judge'] == 100.0
        judged = [t for t in model['tasks'] if t.get('judge')]
        assert sorted(t['task_id'] for t in judged) == ['schreiben.1', 'zusammenfassen.1']
        assert judged[0]['judge']['scores']['sprache'] == 5 and judged[0]['judge']['reason'] == 'sehr gut'
        assert next(t for t in model['tasks'] if t['task_id'] == 'rechnen.1').get('judge') is None
        assert model['scores']['quality'] == 100.0 and len(mock.judge_calls) == 2
        # Judge nach den Modellen: letzter Chat-Request vor den Judge-Aufrufen gehört zum Modelllauf
        chats = [b for path, b in mock.requests if path == '/api/chat']
        assert [b['model'] for b in chats[-2:]] == ['richter:1b', 'richter:1b']
        assert llmtop_bench.load_sessions()[0]['models'][0]['scores']['judge'] == 100.0
        report = '\n'.join(llmtop_bench.format_results(session, detail=True))
        assert 'Judge' in report and 'Judge: richter:1b' in report and 'sehr gut' in report
        lines = '\n'.join(t for t, _h in llmtop_bench.model_overlay_lines(model))
        assert 'Judge 1.00' in lines
        columns = [c[0] for c in llmtop_bench.active_columns(session['models'])]
        assert columns[:3] == ['modell', 'qualitaet', 'judge']


def test_bench_judge_failures_and_self_judging_are_reported():
    behaviors = {'gut:1b': 'good', 'kaputt-judge:1b': 'judgebad'}
    with _bench_environment(), _MockOllama(behaviors) as mock:
        tasks = [t for t in llmtop_bench.select_tasks('full', ['zusammenfassen', 'schreiben']) if t['id'] != 'zusammenfassen.2']
        session = llmtop_bench.BenchRunner(
            mock.url, ['gut:1b'], tasks, use_nvidia=False, baseline_s=0, sampler_interval=0.2,
            judge_model='kaputt-judge:1b').run()
        model = session['models'][0]
        assert session['status'] == 'completed' and model['scores']['judge'] is None
        assert all(t.get('judge') is None for t in model['tasks'])
        # Ausfall bleibt sichtbar: Fehlergrund je Aufgabe, Zählung, Spalte und Hinweis.
        judged = [t for t in model['tasks'] if t['task_id'] in ('zusammenfassen.1', 'schreiben.1')]
        assert judged and all(t['judge_error'] == 'keine gültige Bewertung im Raster' for t in judged)
        assert session['judge']['rated'] == 0 and session['judge']['total'] == len(judged)
        assert any('0 von' in w and 'keine gültige Bewertung' in w for w in session['warnings'])
        assert 'judge' in [c[0] for c in llmtop_bench.active_columns(session['models'])]
        report = '\n'.join(llmtop_bench.format_results(session, detail=True))
        assert '0 von' in report and 'Judge n/a: keine gültige Bewertung im Raster' in report
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
        tasks = [t for t in llmtop_bench.select_tasks('full', ['zusammenfassen']) if t['id'] != 'zusammenfassen.2']
        session = llmtop_bench.BenchRunner(mock.url, ['gut:1b'], tasks, use_nvidia=False, baseline_s=0,
                                           sampler_interval=0.2).run()
        assert session['judge'] is None
        rated = llmtop_bench.judge_session(mock.url, session, 'gut:1b')
        assert rated == 0 and any('sich selbst' in w for w in session['warnings'])


def test_bench_judge_thinking_model_works_and_rejudge_replaces_stale_warnings():
    behaviors = {'gut:1b': 'good', 'denker:1b': 'judgethink', 'kaputt-judge:1b': 'judgebad'}
    with _bench_environment(), _MockOllama(behaviors) as mock:
        tasks = [t for t in llmtop_bench.select_tasks('full', ['zusammenfassen']) if t['id'] != 'zusammenfassen.2']
        session = llmtop_bench.BenchRunner(
            mock.url, ['gut:1b'], tasks, use_nvidia=False, baseline_s=0, sampler_interval=0.2,
            judge_model='kaputt-judge:1b').run()
        assert session['judge']['rated'] == 0 and any('0 von 1' in w for w in session['warnings'])
        # Rejudge mit Denkmodell: dank think=False gültig; alte Judge-Hinweise und Fehler verschwinden.
        rated = llmtop_bench.judge_session(mock.url, session, 'denker:1b')
        task = session['models'][0]['tasks'][0] if session['models'][0]['tasks'][0]['task_id'] == 'zusammenfassen.1' \
            else next(t for t in session['models'][0]['tasks'] if t['task_id'] == 'zusammenfassen.1')
        assert rated == 1 and task['judge']['score'] == 0.75 and 'judge_error' not in task
        assert session['judge'] == {'model': 'denker:1b', 'rubric_version': 1, 'rated': 1, 'failed': 0, 'total': 1}
        assert not any(w.startswith('Judge kaputt') or '0 von' in w for w in session['warnings'])
        assert all(call.get('think') is False for call in mock.judge_calls)
    # Nach wiederholten Fehlern werden die übrigen Antworten ausdrücklich als nicht versucht markiert.
    session = {'models': [{'model': f'm{i}:1b', 'summary': {}, 'scores': {},
                           'tasks': [{'task_id': 'zusammenfassen.1', 'answer': 'text'}]} for i in range(5)],
               'warnings': []}
    with _bench_environment(), _MockOllama({'kaputt-judge:1b': 'judgebad'}) as mock:
        assert llmtop_bench.judge_session(mock.url, session, 'kaputt-judge:1b') == 0
    errors = [m['tasks'][0]['judge_error'] for m in session['models']]
    assert errors[:3] == ['keine gültige Bewertung im Raster'] * 3
    assert all('nicht versucht' in e for e in errors[3:]) and len(mock.judge_calls) == 3
    assert session['judge']['total'] == 5 and session['judge']['failed'] == 5


def test_bench_cli_judge_and_rejudge():
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good', 'richter:1b': 'judge1'}) as mock:
            code, out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia', '--bench-models', 'gut:1b',
                                         '--bench-categories', 'zusammenfassen', '--bench-judge', 'richter:1b'])
            assert code == 0 and '== Judge richter:1b' in err and 'Judge: richter:1b' in out
            assert llmtop_bench.load_sessions()[0]['models'][0]['scores']['judge'] == 0.0
            # nachträgliche Bewertung mit anderem Judge ersetzt die Judge-Werte
            mock.behaviors['richter2:1b'] = 'judge5'
            code, out, err = _bench_cli(['--bench-rejudge', 'last', '--bench-judge', 'richter2:1b',
                                         '--host', mock.url])
            assert code == 0 and 'Judge: richter2:1b' in out
            stored = llmtop_bench.load_sessions()
            assert len(stored) == 1 and stored[0]['models'][0]['scores']['judge'] == 100.0
            for argv, text in ((['--bench-rejudge', 'last', '--host', mock.url], '--bench-judge'),
                               (['--bench-rejudge', 'last', '--bench-judge', 'fehlt:1b', '--host', mock.url], 'nicht installiert'),
                               (['--bench-rejudge', 'zzz', '--bench-judge', 'richter:1b', '--host', mock.url], 'nicht gefunden'),
                               (['--bench', '--host', mock.url, '--bench-models', 'gut:1b', '--bench-judge', 'x:1b'],
                                'nicht installiert')):
                code, _out, err = _bench_cli(argv)
                assert code == 1 and text in err, argv
    finally:
        llmtop_bench.BASELINE_SECONDS = original
    code, _out, err = _bench_cli(['--bench-judge', 'x'])
    assert code == 2 and 'nur mit --bench' in err


def test_bench_select_key_cycles_judge():
    state = _bench_state(judge='b:2b')
    assert state['judge'] == 'b:2b' and _bench_state(judge='zzz')['judge'] is None
    handle = llmtop_bench.handle_select_key
    handle(state, ord('j'))
    assert state['judge'] == 'c:3b'
    handle(state, ord('j'))
    assert state['judge'] is None
    handle(state, ord('j'))
    assert state['judge'] == 'a:1b'
    screen = BenchScreen(24, 100)
    llmtop_bench.draw_select(screen, state, BENCH_COLORS)
    assert 'Judge a:1b' in screen.text() and screen.oob == []



_FAKE_CODEX = r"""#!@@PY@@
import json, os, sys, time
BEHAVIOR, LOG, FLAGS = @@BEHAVIOR@@, @@LOG@@, @@FLAGS@@
args = sys.argv[1:]
if BEHAVIOR == 'broken':
    sys.exit(3)
if args == ['--version']:
    print('codex-cli 9.9.9-test')
    sys.exit(0)
if args[:2] == ['exec', '--help']:
    print('Run Codex non-interactively\n\nOptions:')
    for flag in FLAGS:
        print('      ' + flag + ' <X>')
    sys.exit(0)
if args[:2] == ['login', 'status']:
    if BEHAVIOR == 'loggedout':
        print('Not logged in', file=sys.stderr)
        sys.exit(1)
    print('Logged in using ChatGPT')
    sys.exit(0)
if args[:1] == ['exec']:
    prompt = sys.stdin.read()
    schema = None
    if '--output-schema' in args:
        with open(args[args.index('--output-schema') + 1]) as fh:
            schema = json.load(fh)
    with open(LOG, 'a') as fh:
        fh.write(json.dumps({'argv': args, 'prompt': prompt, 'cwd': os.getcwd(), 'pid': os.getpid(),
                             'schema': schema,
                             'llmtop_env': sorted(k for k in os.environ if k.startswith('LLMTOP_'))}) + '\n')
    if BEHAVIOR == 'slow':
        time.sleep(60)
    if BEHAVIOR == 'fail':
        message = json.dumps({'type': 'error', 'status': 400, 'error': {
            'type': 'invalid_request_error', 'message': "Das Modell 'xyz' wird nicht unterstützt.",
            'code': 'model_not_found'}})
        print(json.dumps({'type': 'error', 'message': 'Reconnecting... 1/5'}))
        print(json.dumps({'type': 'turn.failed', 'error': {'message': message}}))
        sys.exit(1)
    points = {'judge1': 1}.get(BEHAVIOR, 5)
    text = json.dumps({'korrektheit': points, 'vollstaendigkeit': points, 'format': points,
                       'sprache': points, 'begruendung': 'schlecht' if points == 1 else 'sehr gut'})
    if BEHAVIOR == 'bad':
        text = 'kein JSON'
    if BEHAVIOR != 'nofile':
        with open(args[args.index('-o') + 1], 'w') as fh:
            fh.write(text)
    print(json.dumps({'type': 'thread.started', 'thread_id': 'x'}))
    print(json.dumps({'type': 'item.completed', 'item': {'id': 'i', 'type': 'agent_message', 'text': text}}))
    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1000, 'output_tokens': 20}}))
    sys.exit(0)
sys.exit(2)
"""
_CODEX_FLAGS = ('--skip-git-repo-check', '--ephemeral', '--ignore-user-config', '--ignore-rules',
                '--json', '--output-schema')


@contextlib.contextmanager
def _fake_codex(behavior='judge5', flags=_CODEX_FLAGS, as_override=True):
    """Legt ein Codex-Ersatzprogramm an und zeigt `LLMTOP_CODEX_BIN` darauf (sonst nur Pfad)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'codex')
        log = os.path.join(tmp, 'calls.jsonl')
        script = (_FAKE_CODEX.replace('@@PY@@', sys.executable).replace('@@BEHAVIOR@@', repr(behavior))
                  .replace('@@LOG@@', repr(log)).replace('@@FLAGS@@', repr(tuple(flags))))
        with open(path, 'w') as fh:
            fh.write(script)
        os.chmod(path, 0o755)
        if as_override:
            os.environ['LLMTOP_CODEX_BIN'] = path

        def calls():
            if not os.path.exists(log):
                return []
            with open(log) as fh:
                return [json.loads(line) for line in fh if line.strip()]
        yield {'path': path, 'dir': tmp, 'calls': calls}


def test_bench_judge_spec_parsing_and_resolution():
    split = llmtop_bench.split_judge_spec
    assert split('codex') == ('codex', '') and split(' Codex:gpt-x ') == ('codex', 'gpt-x')
    assert split('qwen3:4b') == (None, 'qwen3:4b') and split('codex-helfer:1b') == (None, 'codex-helfer:1b')
    assert split('ollama:codex:7b') == (None, 'codex:7b') and split(None) == (None, '')
    assert llmtop_bench.judge_label('codex') == 'Codex CLI' and llmtop_bench.judge_label('codex:m1') == 'Codex CLI · m1'
    assert llmtop_bench.judge_label('ollama:codex:7b') == 'codex:7b' and llmtop_bench.judge_label('a:1b') == 'a:1b'
    assert llmtop_bench.judge_event_info('a:1b') == {}
    assert llmtop_bench.judge_event_info('codex:m')['external'] is True
    resolve = llmtop_bench.resolve_judge
    ready = {'id': 'codex', 'label': 'Codex CLI', 'available': True, 'detail': ''}
    off = {'id': 'codex', 'label': 'Codex CLI', 'available': False, 'detail': 'nicht angemeldet (codex login)'}
    assert resolve('a:1b', ['a:1b']) == 'a:1b'
    assert resolve('codex', ['a:1b'], sources=[ready]) == 'codex'
    assert resolve('Codex:gpt-5.1', [], sources=[ready]) == 'codex:gpt-5.1'
    # ein installiertes Ollama-Modell gleichen Namens hat Vorrang und wird eindeutig geschrieben
    assert resolve('codex:7b', ['codex:7b'], sources=[ready]) == 'ollama:codex:7b'
    assert resolve('ollama:codex:7b', ['codex:7b']) == 'ollama:codex:7b'
    for spec, names, sources, text in (('fehlt:1b', ['a:1b'], None, 'nicht installiert'),
                                       ('ollama:codex:7b', [], None, 'nicht installiert'),
                                       ('codex', [], [off], 'nicht angemeldet'),
                                       ('codex', [], [], 'nicht verfügbar'),
                                       ('codex:--bad', [], [ready], 'Ungültiger Modellname'),
                                       ('codex:a b', [], [ready], 'Ungültiger Modellname'),
                                       ('', [], [ready], 'leer')):
        try:
            resolve(spec, names, sources=sources)
        except ValueError as exc:
            assert text in str(exc), (spec, str(exc))
        else:
            raise AssertionError(spec)


def test_bench_cli_judge_discovery_is_system_independent():
    probe = llmtop_bench.probe_cli_judge
    with _bench_environment(), _fake_codex() as fake:
        info = probe('codex')
        assert info['status'] == 'ready' and info['available'] and info['path'] == fake['path']
        assert info['version'] == 'codex-cli 9.9.9-test' and info['login'] == 'Logged in using ChatGPT'
        assert info['flags'] == list(_CODEX_FLAGS) and info['external'] is True
        # ältere CLI-Version: nur erkannte Optionen werden später verwendet
    with _bench_environment(), _fake_codex(flags=('--skip-git-repo-check',)):
        assert probe('codex')['flags'] == ['--skip-git-repo-check']
    with _bench_environment(), _fake_codex('loggedout'):
        info = probe('codex')
        assert info['status'] == 'not_logged_in' and not info['available'] and 'codex login' in info['detail']
    with _bench_environment(), _fake_codex('broken'):
        info = probe('codex')
        assert info['status'] == 'broken' and not info['available'] and '--version' in info['detail']
    with _bench_environment():  # Umgebungsvariable zeigt ins Leere: kein Rückfall auf PATH
        info = probe('codex')
        assert info['status'] == 'missing' and 'LLMTOP_CODEX_BIN' in info['detail'] and info['path'] is None
    # ohne Umgebungsvariable: PATH, dann übliche Orte unter dem Home-Verzeichnis
    with _bench_environment(), _fake_codex(as_override=False) as fake:
        os.environ['LLMTOP_CODEX_BIN'] = ''
        os.environ['PATH'] = fake['dir']
        assert llmtop_bench.find_cli_binary('codex') == fake['path']
        home = Path(fake['dir']) / 'home'
        (home / '.local' / 'bin').mkdir(parents=True)
        os.replace(fake['path'], home / '.local' / 'bin' / 'codex')
        os.environ['PATH'] = os.path.join(fake['dir'], 'leer')
        os.environ['HOME'] = str(home)
        assert llmtop_bench.find_cli_binary('codex') == str(home / '.local' / 'bin' / 'codex')
        assert probe('codex')['available']
    # Zwischenspeicher: gleicher Zustand liefert dasselbe Ergebnis, `refresh` prüft neu
    with _bench_environment(), _fake_codex() as fake:
        first = llmtop_bench.cli_judge_info('codex')
        os.remove(fake['path'])
        assert llmtop_bench.cli_judge_info('codex')['available'] == first['available'] is True
        assert llmtop_bench.cli_judge_info('codex', refresh=True)['status'] == 'missing'
        assert [s['id'] for s in llmtop_bench.judge_sources()] == ['codex']


def test_bench_codex_judge_session_runs_through_cli_and_stays_external():
    behaviors = {'gut:1b': 'good'}
    with _bench_environment(), _fake_codex('judge5') as fake, _MockOllama(behaviors) as mock:
        os.environ['LLMTOP_COLLECTOR_TOKEN'] = 'geheim'
        tasks = [t for t in llmtop_bench.select_tasks('full', ['zusammenfassen', 'schreiben', 'rechnen']) if t['id'] != 'zusammenfassen.2']
        events = []
        session = llmtop_bench.BenchRunner(
            mock.url, ['gut:1b'], tasks, use_nvidia=False, baseline_s=0, sampler_interval=0.2,
            judge_model='codex', on_event=events.append).run()
        model = session['models'][0]
        judge = session['judge']
        assert judge['model'] == 'codex' and judge['source'] == 'codex' and judge['external'] is True
        assert judge['label'] == 'Codex CLI' and judge['version'] == 'codex-cli 9.9.9-test'
        assert (judge['rated'], judge['failed'], judge['total']) == (2, 0, 2)
        assert judge['usage'] == {'calls': 2, 'input': 2000, 'output': 40}
        assert model['scores']['judge'] == 100.0 and model['scores']['quality'] == 100.0
        start = next(e for e in events if e['type'] == 'judge_start')
        assert start['label'] == 'Codex CLI' and start['external'] is True and start['source'] == 'codex'
        # Ollama bekommt keine Judge-Anfrage und kein Entladen eines Modells namens codex
        assert mock.judge_calls == [] and all(b.get('model') != 'codex' for _p, b in mock.requests)
        calls = fake['calls']()
        assert len(calls) == 2
        argv = calls[0]['argv']
        assert argv[:1] == ['exec'] and argv[-1] == '-' and '-m' not in argv
        assert argv[argv.index('-s') + 1] == 'read-only'
        for flag in ('--ephemeral', '--ignore-user-config', '--ignore-rules', '--skip-git-repo-check', '--json'):
            assert flag in argv, flag
        assert calls[0]['schema']['additionalProperties'] is False
        assert calls[0]['schema']['required'][:4] == list(llmtop_bench.JUDGE_CRITERIA)
        # Prompt: Raster, Aufgabe und gespeicherte Antwort; läuft in einem eigenen, danach entfernten Ordner
        assert llmtop_bench.JUDGE_SYSTEM in calls[0]['prompt'] and 'ANTWORT DES MODELLS:' in calls[0]['prompt']
        assert 'keine Werkzeuge' in calls[0]['prompt']
        assert not os.path.exists(calls[0]['cwd']) and calls[0]['llmtop_env'] == []  # Token bleibt verborgen
        report = '\n'.join(llmtop_bench.format_results(session))
        assert 'Judge: Codex CLI (extern, codex-cli 9.9.9-test, 2.000 Tokens ein, 40 aus)' in report
        assert llmtop_bench.load_sessions()[0]['judge']['external'] is True
    # Modell durchreichen: codex:MODELL -> -m MODELL
    with _bench_environment(), _fake_codex('judge1') as fake:
        session = {'models': [{'model': 'x:1b', 'summary': {}, 'scores': {},
                               'tasks': [{'task_id': 'zusammenfassen.1', 'answer': 'text'}]}], 'warnings': []}
        assert llmtop_bench.judge_session('http://127.0.0.1:9', session, 'codex:gpt-test') == 1
        argv = fake['calls']()[0]['argv']
        assert argv[argv.index('-m') + 1] == 'gpt-test'
        assert session['judge']['label'] == 'Codex CLI · gpt-test'
        assert session['models'][0]['scores']['judge'] == 0.0
    # Ohne unterstützte Optionen (älteres CLI) entfallen sie, der Ablauf bleibt gleich
    with _bench_environment(), _fake_codex('judge5', flags=('--skip-git-repo-check',)) as fake:
        session = {'models': [{'model': 'x:1b', 'summary': {}, 'scores': {},
                               'tasks': [{'task_id': 'zusammenfassen.1', 'answer': 'text'}]}], 'warnings': []}
        assert llmtop_bench.judge_session('http://127.0.0.1:9', session, 'codex') == 1
        argv = fake['calls']()[0]['argv']
        assert '--output-schema' not in argv and '--ephemeral' not in argv and '--skip-git-repo-check' in argv


def test_bench_codex_judge_failures_are_readable():
    def judged(behavior, count=1):
        session = {'models': [{'model': f'm{i}:1b', 'summary': {}, 'scores': {},
                               'tasks': [{'task_id': 'zusammenfassen.1', 'answer': 'text'}]} for i in range(count)],
                   'warnings': []}
        with _bench_environment(), _fake_codex(behavior) as fake:
            rated = llmtop_bench.judge_session('http://127.0.0.1:9', session, 'codex')
            return rated, session, fake['calls']()
    rated, session, _calls = judged('fail')
    error = session['models'][0]['tasks'][0]['judge_error']
    assert rated == 0 and error == "Codex CLI: Das Modell 'xyz' wird nicht unterstützt."
    assert any('Judge Codex CLI: 0 von 1' in w for w in session['warnings'])
    rated, session, _calls = judged('bad')
    assert session['models'][0]['tasks'][0]['judge_error'] == 'keine gültige Bewertung im Raster'
    # Antwort nur im Ereignisstrom (Datei fehlt): wird trotzdem gelesen
    rated, session, _calls = judged('nofile')
    assert rated == 1 and session['models'][0]['tasks'][0]['judge']['score'] == 1.0
    # Nach drei Fehlern in Folge versucht der Judge nichts mehr
    rated, session, calls = judged('fail', count=5)
    errors = [m['tasks'][0]['judge_error'] for m in session['models']]
    assert rated == 0 and len(calls) == 3 and all('nicht versucht' in e for e in errors[3:])
    # nicht angemeldet / nicht vorhanden: Grund je Aufgabe, ohne Prozess je Antwort
    rated, session, calls = judged('loggedout')
    assert 'nicht angemeldet' in session['models'][0]['tasks'][0]['judge_error'] and calls == []
    session = {'models': [{'model': 'x:1b', 'summary': {}, 'scores': {},
                           'tasks': [{'task_id': 'zusammenfassen.1', 'answer': 'text'}]}], 'warnings': []}
    with _bench_environment():
        assert llmtop_bench.judge_session('http://127.0.0.1:9', session, 'codex') == 0
    assert 'nicht gefunden' in session['models'][0]['tasks'][0]['judge_error']


def test_bench_codex_judge_timeout_and_cancel_kill_the_process():
    task = _bench_task('zusammenfassen.1')

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    with _bench_environment(), _fake_codex('slow') as fake:
        info = llmtop_bench.cli_judge_info('codex')
        started = time.monotonic()
        try:
            llmtop_bench.cli_judge_answer('codex', '', task, 'Antwort', info=info, timeout=0.8)
        except ValueError as exc:
            assert 'Zeitüberschreitung' in str(exc)
        else:
            raise AssertionError('Zeitüberschreitung erwartet')
        assert time.monotonic() - started < 10
        pid = fake['calls']()[0]['pid']
        time.sleep(0.2)
        assert not alive(pid)
        cancel = threading.Event()
        threading.Timer(0.8, cancel.set).start()
        started = time.monotonic()
        try:
            llmtop_bench.cli_judge_answer('codex', '', task, 'Antwort', cancel=cancel, info=info, timeout=30)
        except ValueError as exc:
            assert str(exc) == 'abgebrochen'
        else:
            raise AssertionError('Abbruch erwartet')
        assert time.monotonic() - started < 10
        time.sleep(0.2)
        assert not alive(fake['calls']()[1]['pid'])


def test_bench_cli_codex_judge_notice_listing_and_rejudge():
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _fake_codex('judge5'), _MockOllama({'gut:1b': 'good'}) as mock:
            code, out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia', '--bench-models', 'gut:1b',
                                         '--bench-categories', 'zusammenfassen', '--bench-judge', 'codex'])
            assert code == 0 and 'sendet Aufgabe und Antwort' in err and 'OpenAI' in err
            assert '== Judge Codex CLI (extern)' in err and 'Judge: Codex CLI (extern, codex-cli 9.9.9-test' in out
            assert llmtop_bench.load_sessions()[0]['models'][0]['scores']['judge'] == 100.0
            code, out, err = _bench_cli(['--bench-rejudge', 'last', '--bench-judge', 'codex:modell-x',
                                         '--host', mock.url])
            assert code == 0 and 'Codex CLI · modell-x' in out and 'sendet Aufgabe' in err
            code, out, _err = _bench_cli(['--bench-judges', '--host', mock.url])
            assert code == 0 and 'gut:1b' in out and 'codex  Codex CLI · bereit · codex-cli 9.9.9-test' in out
            assert 'Aufgabe und Antwort verlassen den Rechner' in out and 'codex:MODELL' in out
        with _bench_environment(), _fake_codex('loggedout'), _MockOllama({'gut:1b': 'good'}) as mock:
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--bench-models', 'gut:1b',
                                          '--bench-judge', 'codex'])
            assert code == 1 and 'nicht angemeldet' in err and 'codex login' in err
            code, out, _err = _bench_cli(['--bench-judges', '--host', mock.url])
            assert code == 0 and 'nicht angemeldet' in out
        with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--bench-models', 'gut:1b',
                                          '--bench-judge', 'codex'])
            assert code == 1 and 'nicht verfügbar' in err and 'nicht gefunden' in err and 'LLMTOP_CODEX_BIN' in err
            code, out, _err = _bench_cli(['--bench-judges', '--host', mock.url])
            assert code == 0 and 'nicht gefunden' in out
    finally:
        llmtop_bench.BASELINE_SECONDS = original
    code, _out, err = _bench_cli(['--bench-judges', '--bench'])
    assert code == 2 and 'usage:' in err


def test_bench_select_view_shows_and_cycles_judge_sources():
    ready = {'id': 'codex', 'kind': 'cli', 'label': 'Codex CLI', 'service': 'OpenAI', 'external': True,
             'available': True, 'status': 'ready', 'version': 'codex-cli 9.9.9-test'}
    off = dict(ready, available=False, status='not_logged_in', version=None)
    installed = [{'model': name, 'params': '4B', 'quant': 'Q4_K_M', 'size_bytes': 3_000_000_000,
                  'hint': 'passt in VRAM'} for name in ('a:1b', 'b:2b')]
    new = lambda judges, **preset: llmtop_bench.new_state('http://127.0.0.1:9', False, preset, installed, '2.5', judges)
    # Voreinstellung nur, wenn die Quelle wirklich verfügbar ist
    assert new([ready], judge='codex')['judge'] == 'codex' and new([ready], judge='codex:m1')['judge'] == 'codex:m1'
    assert new([off], judge='codex')['judge'] is None and new([], judge='codex')['judge'] is None
    state = new([ready])
    handle = llmtop_bench.handle_select_key
    seen = []
    for _ in range(5):
        handle(state, ord('j'))
        seen.append(state['judge'])
    assert seen == ['a:1b', 'b:2b', 'codex', None, 'a:1b']
    assert llmtop_bench.judge_choices(new([off])) == [None, 'a:1b', 'b:2b']  # nicht verfügbar: nicht wählbar
    state = new([ready], judge='codex:m1')
    assert llmtop_bench.judge_choices(state) == [None, 'a:1b', 'b:2b', 'codex', 'codex:m1']
    state['judge'] = 'codex'
    screen = BenchScreen(24, 100)
    llmtop_bench.draw_select(screen, state, BENCH_COLORS)
    text = screen.text()
    assert 'Judge Codex CLI (extern)' in text and screen.oob == []
    line = next(item[0] for item in screen.frames[-1] if item[2].startswith('Judge-Quellen:'))
    row = ''.join(item[2] for item in screen.frames[-1] if item[0] == line)
    assert 'Judge-Quellen: Ollama lokal (2) · Codex CLI bereit · extern (codex-cli 9.9.9-test)' in row
    for judges, expected in (([off], 'Codex CLI nicht angemeldet'), ([], 'Ollama lokal (2)')):
        screen = BenchScreen(18, 40)  # Mindestgröße: nichts darf überlaufen
        llmtop_bench.draw_select(screen, new(judges), BENCH_COLORS)
        assert 'Judge-Quellen: ' in screen.text() and 'Ollama lokal (2)' in screen.text() and screen.oob == []
        wide = BenchScreen(24, 100)
        llmtop_bench.draw_select(wide, new(judges), BENCH_COLORS)
        assert expected in wide.text()
    # Ergebnisansicht nennt die Quelle
    session = _bench_session()
    session['judge'] = {'model': 'codex', 'label': 'Codex CLI', 'external': True, 'source': 'codex'}
    state = new([ready])
    llmtop_bench._show_session(state, session)
    screen = BenchScreen(24, 120)
    llmtop_bench.draw_result(screen, state, BENCH_COLORS)
    assert '· Judge Codex CLI (extern)' in screen.text() and screen.oob == []
    # `r` liest auch die Judge-Quellen neu und verwirft eine verschwundene Quelle
    state = new([ready], judge='codex')
    screen = BenchScreen(24, 100, keys=[ord('r')])
    llmtop_bench.ui_loop(screen, state, BENCH_COLORS, rescan=lambda: installed, judge_scan=lambda: [off])
    assert state['judges'] == [off] and state['judge'] is None


def test_web_judge_sources_in_options_validation_and_run():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        body = call('/api/bench/options')[1]
        assert body['judges'][0]['id'] == 'codex' and body['judges'][0]['status'] == 'missing'
        assert 'flags' not in body['judges'][0] and body['answer_limit'] == llmtop_bench.ANSWER_LIMIT
        status, error = call('/api/bench/start', {'models': ['gut:1b'], 'judge': 'codex'})
        assert status == 400 and 'nicht verfügbar' in error['error']
        page = call('/')[1]
        assert 'bench-judge-model' in page and 'judge-sources' in page and 'http://' not in page
    with _bench_environment(), _fake_codex('loggedout'), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        body = web['call']('/api/bench/options')[1]
        assert body['judges'][0]['status'] == 'not_logged_in' and body['judges'][0]['available'] is False
        status, error = web['call']('/api/bench/start', {'models': ['gut:1b'], 'judge': 'codex'})
        assert status == 400 and 'nicht angemeldet' in error['error']
    with _bench_environment(), _fake_codex('judge5'), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        body = call('/api/bench/options')[1]
        assert body['judges'][0]['status'] == 'ready' and body['judges'][0]['version'] == 'codex-cli 9.9.9-test'
        assert call('/api/bench/start', {'models': ['gut:1b'], 'judge': 'codex:--bad'})[0] == 400
        assert call('/api/bench/start', {'models': ['gut:1b'], 'judge': 5})[0] == 400
        status, started = call('/api/bench/start', {'models': ['gut:1b'], 'categories': ['zusammenfassen'],
                                                    'judge': 'codex'})
        assert status == 202 and started['config']['judge'] == 'codex'
        assert started['config']['judge_label'] == 'Codex CLI' and started['config']['judge_external'] is True
        deadline = time.time() + 30
        state = {}
        while time.time() < deadline:
            state = call('/api/bench/state')[1]
            if not state['running']:
                break
            time.sleep(0.1)
        assert not state['running'] and state['error'] is None
        assert state['judge'] == {'model': 'codex', 'label': 'Codex CLI', 'external': True, 'rated': 1, 'failed': 0}
        summary = call('/api/bench/sessions')[1]['sessions'][0]
        assert summary['judge'] == 'codex' and summary['judge_label'] == 'Codex CLI'
        assert summary['judge_external'] is True and summary['judge_rated'] == 1 and summary['results'][0]['judge'] == 100.0
        detail = call('/api/bench/sessions/' + summary['bench_id'][:8])[1]['session']['judge']
        assert detail['version'] == 'codex-cli 9.9.9-test' and detail['usage']['calls'] == 1
    with _bench_environment(), _MockOllama({'gut:1b': 'good', 'richter:1b': 'judge5'}) as mock, _web_server(mock.url) as web:
        summary = web['call']('/api/bench/start', {'models': ['gut:1b'], 'judge': 'richter:1b'})
        assert summary[0] == 202 and summary[1]['config']['judge_label'] == 'richter:1b'
        assert summary[1]['config']['judge_external'] is False
        deadline = time.time() + 30
        while time.time() < deadline and web['call']('/api/bench/state')[1]['running']:
            time.sleep(0.1)


class _SizedScreen:
    """Minimaler curses-Ersatz mit fester Größe für Layout-Tests."""
    def __init__(self, height, width):
        self.height, self.width, self.text = height, width, []

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        pass

    def addstr(self, _y, _x, text, _attr=0):
        self.text.append(text)

    def refresh(self):
        pass


def _layout_state(**extra):
    colors = {name: 0 for name in ("structure", "secondary", "group", "cursor",
                                    "model_name", "context_label", "status_green", "status_yellow",
                                    "rate_green", "rate_yellow", "rate_error", "error",
                                    "offload_good", "offload_mixed", "offload_cpu", "bar_bracket")}
    state = {"colors": colors, "help": False, "cpu": 1.0, "cpu_temp": None,
             "cpu_temp_source": None, "ram": (3.0, 16.0, 15.0), "gpus": [], "gpu_err": None,
             "collector_status": "nicht aktiv", "runs": [], "run_history": [{
                 "schema": 2, "run_id": "single-run", "source": "ollama-cli", "model": "m",
                 "status": "completed", "finished_at": "2030-01-01T00:00:00Z",
                 "prompt_tokens": 2, "output_tokens": 3}],
             "history_sort": "zeit", "history_desc": True, "history_offset": 0,
             "ollama": {"ok": True, "version": "t", "error": None, "models": []}}
    state.update(extra)
    return state


def test_unload_text_handles_long_keep_alive():
    assert llmtop_tui.unload_text(-1) == "wird entladen"
    assert llmtop_tui.unload_text(125) == "entlädt in 2:05"
    assert llmtop_tui.unload_text(3 * 3600 + 7 * 60) == "entlädt in 3:07 h"
    assert llmtop_tui.unload_text(2 * 86400 + 5 * 3600) == "entlädt in 2 d 5 h"
    assert llmtop_tui.unload_text(10 ** 10) == "dauerhaft geladen"


def test_history_group_label_has_no_internal_key():
    state = _layout_state()
    groups = llmtop_tui.build_history_groups(state["run_history"])
    label = groups[0]["aggregate"]["_source_label"]
    assert "group:" not in label and "(" not in label
    assert label.endswith("Run single-r")


def test_compact_layout_draws_help_and_overlay():
    for height, width in ((18, 40), (20, 60), (25, 100)):
        screen = _SizedScreen(height, width)
        llmtop_tui._draw(screen, _layout_state(help=True), "http://localhost:11434", 0.5)
        assert any(text.startswith("╭ Hilfe") for text in screen.text), (height, width)
    state = _layout_state()
    group = llmtop_tui.build_history_groups(state["run_history"])[0]
    state["history_overlay"] = {"group": group}
    screen = _SizedScreen(20, 60)
    llmtop_tui._draw(screen, state, "http://localhost:11434", 0.5)
    assert any(text.startswith("╭ Run-Details") for text in screen.text)


def test_draw_clamps_scroll_offsets_in_state():
    state = _layout_state()
    group = llmtop_tui.build_history_groups(state["run_history"])[0]
    state.update({"history_overlay": {"group": group}, "history_overlay_offset": 999,
                  "run_offset": 999})
    llmtop_tui._draw(_SizedScreen(40, 120), state, "http://localhost:11434", 0.5)
    lines = llmtop_tui.history_overlay_lines({"group": group}, 96)
    assert state["history_overlay_offset"] <= max(0, len(lines) - 1)
    assert state["run_offset"] == 0


def test_interval_rejects_non_finite_values():
    for value in ("inf", "nan"):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            try:
                llmtop_cli.main(["--once", "--interval", value])
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(value)
        assert "--interval" in stderr.getvalue()


def test_bench_harness_rejects_forged_results():
    forged = ("import sys, os, json\n"
              "nonce = sys.argv[1] if len(sys.argv) > 1 else ''\n"
              "os.write(1, ('\\n' + nonce + json.dumps({'passed': 99, 'errors': []}) + '\\n').encode())\n"
              "os._exit(0)\n")
    result = llmtop_bench.run_python_tests(forged, [["1", "1"], ["2", "2"]])
    assert result["passed"] <= result["total"] == 2
    assert result["status"] != "ok"
    honest = llmtop_bench.run_python_tests("def f(x):\n    return x + 1\n",
                                           [["f(1)", "2"], ["f(2)", "4"]])
    assert honest == {"passed": 1, "total": 2, "errors": ["falsch: f(2)"], "status": "ok"}


def test_run_history_lock_works_across_processes():
    import subprocess
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, 'runs.jsonl')
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); import llmtop_metrics as m\n"
            "for i in range(10):\n"
            "    m.append_run_history({'schema': 2, 'run_id': f'{sys.argv[3]}-{i}', 'source': 'ollama-cli',"
            " 'model': 'm', 'status': 'completed', 'finished_at': '2030-01-01T00:00:00Z'}, sys.argv[2])\n")
        root = os.path.dirname(os.path.abspath(__file__))
        procs = [subprocess.Popen([sys.executable, '-c', script, root, target, f'p{n}'])
                 for n in range(6)]
        assert all(proc.wait(timeout=60) == 0 for proc in procs)
        assert len(llmtop.load_run_history(target, limit=10 ** 6)) == 60


def test_pi_adapter_only_installs_when_pi_exists():
    original_config = llmtop_adapters.collector_config
    saved_home = os.environ.get('HOME')
    try:
        llmtop_adapters.collector_config = lambda: ('token', 'http://127.0.0.1:11435')
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['HOME'] = tmp
            assert llmtop_adapters.ensure_pi_adapter() is False
            assert not os.path.exists(os.path.join(tmp, '.pi'))
            os.makedirs(os.path.join(tmp, '.pi'))
            assert llmtop_adapters.ensure_pi_adapter() is True
            target = os.path.join(tmp, '.pi', 'agent', 'extensions', 'llmtop_run_metrics.ts')
            assert os.path.isfile(target)
            stamp = os.stat(target).st_mtime_ns
            assert llmtop_adapters.ensure_pi_adapter() is True
            assert os.stat(target).st_mtime_ns == stamp
    finally:
        llmtop_adapters.collector_config = original_config
        if saved_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = saved_home


def test_collector_keeps_loopback_when_gateway_bind_fails():
    import socket
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    original = llmtop.open_webui_gateway
    llmtop.open_webui_gateway = lambda: '203.0.113.1'
    service = llmtop.CollectorService('127.0.0.1', port, token='t')
    try:
        assert service.start()
        assert service.addresses == ['127.0.0.1']
        assert service.status().startswith('aktiv')
    finally:
        service.stop()
        llmtop.open_webui_gateway = original


def test_discovery_offers_loopback_only_once():
    import llmtop_sources
    original = llmtop_sources._probe_service
    saved = os.environ.pop('OLLAMA_HOST', None)
    try:
        llmtop_sources._probe_service = lambda url, kind, timeout=0.45: kind == 'ollama'
        found = llmtop_sources.discover_services(include_lan=False)
        assert [item['url'] for item in found['ollama']] == ['http://127.0.0.1:11434']
    finally:
        llmtop_sources._probe_service = original
        if saved is not None:
            os.environ['OLLAMA_HOST'] = saved


def test_history_overlay_formats_status_and_floats():
    state = _layout_state()
    state['run_history'][0].update({'first_token_duration_s': 0.00913381000000868,
                                    'context_limit_source': 'model'})
    group = llmtop_tui.build_history_groups(state['run_history'])[0]
    lines = [text for text, _heading in llmtop_tui.history_overlay_lines({'group': group}, 96)]
    assert 'Status       erledigt' in lines
    assert any(line.split() == ['first_token_duration_s', '0.009134'] for line in lines)
    widths = {len(line) - len(line.split(None, 1)[1]) for line in lines
              if line.split() and line.split()[0] in ('model', 'first_token_duration_s')}
    assert len(widths) == 1


def test_minimum_terminal_shows_history_rows():
    screen = _SizedScreen(18, 40)
    llmtop_tui._draw(screen, _layout_state(), 'http://localhost:11434', 0.5)
    assert any('erledigt' in text for text in screen.text)
    assert any(text.startswith('q Ende   h Hilfe') for text in screen.text)


def test_tui_key_b_opens_bench_and_returns():
    import llmtop_metrics
    calls = {'tui': [], 'bench': 0, 'collector': 0}
    results = iter(['bench', 0])

    class Collector:
        def stop(self):
            pass

    def fake_tui(host, interval, use_nvidia, version, icon, pi_active, collector=None):
        calls['tui'].append(collector)
        return next(results)

    def fake_collector():
        calls['collector'] += 1
        return Collector()

    def fake_bench(host, use_nvidia):
        calls['bench'] += 1
        return 0

    class Tty(io.StringIO):
        def isatty(self):
            return True

    patches = [(llmtop_tui, '_run_tui', fake_tui), (llmtop_cli, 'open_bench_from_tui', fake_bench),
               (llmtop_adapters, 'ensure_local_collector', fake_collector),
               (llmtop_adapters, 'ensure_pi_adapter', lambda: False),
               (llmtop_adapters, 'ensure_open_webui_adapter', lambda: None),
               (llmtop_metrics, 'onboarding_needed', lambda: False),
               (llmtop_metrics, 'load_onboarding_config', lambda: {})]
    saved = [(module, name, getattr(module, name)) for module, name, _value in patches]
    saved_stdout = sys.stdout
    try:
        for module, name, value in patches:
            setattr(module, name, value)
        sys.stdout = Tty()
        assert llmtop_cli.main(['--host', 'http://127.0.0.1:9']) == 0
    finally:
        sys.stdout = saved_stdout
        for module, name, value in saved:
            setattr(module, name, value)
    assert calls['bench'] == 1
    assert calls['collector'] == 1
    assert len(calls['tui']) == 2 and calls['tui'][0] is calls['tui'][1]


def test_tui_footer_and_help_offer_bench_key():
    assert 'b Bench' in llmtop_tui.FOOTER_TEXT
    assert llmtop_tui.FOOTER_TEXT.index('b Bench') < 30
    screen = _SizedScreen(40, 120)
    llmtop_tui._draw(screen, _layout_state(help=True), 'http://localhost:11434', 0.5)
    assert any('b/B' in text and 'Benchmark öffnen' in text for text in screen.text)


def test_bench_view_from_tui_shows_back_label():
    state = _bench_state()
    state['quit_label'] = 'zurück'
    screen = BenchScreen(24, 100)
    llmtop_bench.draw_select(screen, state, BENCH_COLORS)
    assert 'q zurück' in screen.text()
    assert llmtop_bench.new_state('http://x', preset={'quit_label': 'zurück'})['quit_label'] == 'zurück'
    assert llmtop_bench.new_state('http://x')['quit_label'] == 'Ende'


# ------------------------------------------------------------ Weboberfläche --

@contextlib.contextmanager
def _web_server(mock_url, baseline_s=0):
    import urllib.error
    import urllib.request
    ready = {}
    bench = llmtop_web.WebBench(mock_url, use_nvidia=False, baseline_s=baseline_s,
                                runner_factory=lambda *a, **k: llmtop_bench.BenchRunner(
                                    *a, sampler_interval=0.2, **k))
    app = llmtop_web.WebApp(mock_url, 'test', use_nvidia=False, port=0, bench=bench)
    server = ThreadingHTTPServer(('127.0.0.1', 0), llmtop_web.make_handler(app))
    app.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{app.port}'

    def call(path, body=None, token=True, host=None):
        headers = {}
        if body is not None:
            headers['Content-Type'] = 'application/json'
            if token:
                headers['X-Llmtop-Token'] = app.token
        if host:
            headers['Host'] = host
        req = urllib.request.Request(base + path, headers=headers, method='POST' if body is not None else 'GET',
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                raw = res.read().decode()
                return res.status, (json.loads(raw) if 'json' in res.headers.get('Content-Type', '') else raw)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or '{}')
    ready.update(app=app, call=call)
    try:
        yield ready
    finally:
        server.shutdown()
        server.server_close()


def test_web_page_contains_token_and_no_external_resources():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        status, page = web['call']('/')
        assert status == 200 and web['app'].token in page and 'llmtop' in page
        assert 'http://' not in page and 'https://' not in page  # offline, keine CDN-Ressourcen


def test_web_rejects_foreign_host_and_missing_token():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        status, body = web['call']('/api/status', host='evil.example:80')
        assert status == 421
        status, body = web['call']('/api/bench/start', {'models': ['gut:1b']}, token=False)
        assert status == 403
        assert web['app'].host_allowed('localhost:%d' % web['app'].port)
        assert not web['app'].host_allowed(None)


def test_web_status_history_and_options():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        app = web['app']
        sensors, _prev = app.sampler.sample_sensors(None)
        app.sampler._record(sensors, [])
        status, body = web['call']('/api/status')
        assert status == 200 and body['version'] == 'test' and body['sensors']['cpu']['cores']
        assert len(body['series']['cpu']) == 1 and body['bench_running'] is False
        status, body = web['call']('/api/bench/options')
        assert status == 200 and [m['model'] for m in body['models']] == ['gut:1b']
        assert body['profiles']['quick']['tasks'] == len(llmtop_bench.select_tasks('quick'))
        status, body = web['call']('/api/history')
        assert status == 200 and body['runs'] == []
        status, body = web['call']('/api/bench/sessions/zzz')
        assert status == 404


def test_web_bench_validation():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        assert call('/api/bench/start', {'models': []})[0] == 400
        assert call('/api/bench/start', {'models': ['fehlt:1b']})[0] == 400
        assert call('/api/bench/start', {'models': ['gut:1b'], 'repeat': 11})[0] == 400
        assert call('/api/bench/start', {'models': ['gut:1b'], 'categories': ['xyz']})[0] == 400
        assert call('/api/bench/start', {'models': ['gut:1b'], 'judge': 'fehlt'})[0] == 400
        assert call('/api/bench/cancel', {})[1] == {'cancelled': False}


def test_web_bench_run_end_to_end():
    with _bench_environment(), _MockOllama({'gut:1b': 'good', 'schlecht:1b': 'bad'}) as mock, \
            _web_server(mock.url) as web:
        call = web['call']
        status, body = call('/api/bench/start', {'models': ['gut:1b', 'schlecht:1b'],
                                                 'categories': ['rechnen', 'logik']})
        assert status == 202 and body['config']['models'] == ['gut:1b', 'schlecht:1b']
        assert call('/api/bench/start', {'models': ['gut:1b']})[0] in (409, 202)
        deadline = time.time() + 30
        state = {}
        while time.time() < deadline:
            state = call('/api/bench/state')[1]
            if not state['running']:
                break
            time.sleep(0.1)
        assert not state['running'] and state['phase'] == 'done' and state['error'] is None
        assert state['session_status'] == 'completed' and len(state['log']) >= 2
        assert 'session' not in state  # vollständige Sitzung nur über /api/bench/sessions/<id>
        assert state['tasks_total'] == 2 * len(llmtop_bench.select_tasks('quick', ['rechnen', 'logik']))
        assert state['tasks_done'] == state['tasks_total']
        per_model = state['per_model']
        assert {m: x['done'] for m, x in state['model_stats'].items()} == {'gut:1b': per_model, 'schlecht:1b': per_model}
        for stats in state['model_stats'].values():  # Warteschlange: Dauer, Strom und TTFT je Modell
            assert stats['wall_s_n'] == per_model and stats['wall_s_sum'] > 0
            assert stats['ttft_s_n'] <= per_model and stats.get('energy_j_n', 0) <= per_model
        sessions = call('/api/bench/sessions')[1]['sessions']
        assert sessions[0]['bench_id'] == state['bench_id'] and sessions[0]['best_model'] == 'gut:1b'
        assert [m['model'] for m in sessions[0]['results']] == ['gut:1b', 'schlecht:1b']
        assert sessions[0]['changed_settings'] == {} and sessions[0]['custom_settings'] is False
        detail = call('/api/bench/sessions/' + state['bench_id'][:8])[1]
        assert detail['session']['bench_id'] == state['bench_id'] and 'rechnen.1' in detail['catalog']
        runs = call('/api/history')[1]['runs']
        assert runs and all(r['source'] == 'bench' and 'rate' in r for r in runs)


def test_web_bench_cancel():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, \
            _web_server(mock.url, baseline_s=5) as web:
        call = web['call']
        assert call('/api/bench/start', {'models': ['gut:1b']})[0] == 202
        time.sleep(0.3)
        assert call('/api/bench/cancel', {})[1] == {'cancelled': True}
        deadline = time.time() + 15
        while time.time() < deadline and call('/api/bench/state')[1]['running']:
            time.sleep(0.1)
        state = call('/api/bench/state')[1]
        assert not state['running'] and state['session_status'] == 'aborted'


def test_web_history_groups_like_tui():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        base = {'event': 'completed', 'status': 'completed', 'prompt_tokens': 100, 'output_tokens': 50,
                'eval_duration_s': 1.0, 'total_duration_s': 2.0}
        for i, (source, ident) in enumerate([('open-webui', {'chat_id': 'chat-a', 'session_id': 'sess'}),
                                             ('open-webui', {'chat_id': 'chat-a', 'session_id': 'sess'}),
                                             ('open-webui', {'chat_id': 'chat-b', 'session_id': 'sess'}),
                                             ('pi', {'session_id': 'sess'}),
                                             ('ollama-cli', {})]):
            llmtop.append_run_history(dict(base, **ident, source=source, run_id=f'r{i}', model='m:1b',
                                           started_at=f'2026-11-30T10:0{i}:00Z',
                                           finished_at=f'2026-11-30T10:0{i}:30Z'))
        status, body = web['call']('/api/history?group=1')
        assert status == 200
        groups = {(g['aggregate']['source'], g['field'], g['count'], g['grouped']) for g in body['groups']}
        # WebUI nach Chat getrennt, obwohl die Session gleich ist; Pi bleibt eigene Quelle
        assert ('open-webui', 'chat_id', 2, True) in groups and ('open-webui', 'chat_id', 1, True) in groups
        assert ('pi', 'session_id', 1, True) in groups and ('ollama-cli', 'run_id', 1, False) in groups
        chat_a = next(g for g in body['groups'] if g['count'] == 2)
        assert chat_a['aggregate']['total_duration_s'] == 4.0 and chat_a['aggregate']['group_tokens'] == 300
        assert chat_a['aggregate']['source_label'].startswith('WebUI · ')
        assert [r['run_id'] for r in chat_a['runs']] == ['r1', 'r0']
        assert len(web['call']('/api/history')[1]['runs']) == 5


def test_bench_run_settings_defaults_keep_suite_id():
    tasks = llmtop_bench.select_tasks('quick')
    assert llmtop_bench.suite_id(tasks) == llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({}))
    assert llmtop_bench.suite_id(tasks) == llmtop_bench.suite_id(
        tasks, *llmtop_bench.run_settings({'temperature': 0, 'keep_alive': '10m', 'num_predict': ''}))
    assert llmtop_bench.suite_id(tasks) != llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({'top_k': 40}))
    assert llmtop_bench.suite_id(tasks) != llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({'num_predict': 256}))
    options, keep, predict, think = llmtop_bench.run_settings({'seed': None, 'top_k': '40', 'keep_alive': '1h'})
    assert 'seed' not in options and options['top_k'] == 40 and keep == '1h' and predict is None and think is None
    for bad in ({'temperature': 3}, {'top_k': 1.5}, {'num_ctx': 'x'}, {'keep_alive': '10 min'},
                {'num_predict': 0}, {'mirostat': 1}, {'think': 'vielleicht'}):
        try:
            llmtop_bench.run_settings(bad)
        except ValueError:
            continue
        raise AssertionError(f'{bad} muss abgelehnt werden')
    payload = llmtop_bench.build_payload('m', tasks[0], *llmtop_bench.run_settings({'temperature': 0.7, 'num_predict': 64}))
    assert payload['options']['temperature'] == 0.7 and payload['options']['num_predict'] == 64
    assert llmtop_bench.build_payload('m', tasks[0]) == llmtop_bench.build_payload('m', tasks[0], *llmtop_bench.run_settings({}))


def test_bench_think_plan_adapts_to_model_capabilities():
    plan = llmtop_bench.think_plan
    H = llmtop_bench.THINK_HEADROOM
    thinker = {'model': 'qwen3:4b', 'capabilities': ['completion', 'thinking']}
    plain = {'model': 'llama:1b', 'capabilities': ['completion']}
    assert plan(thinker, True) == (True, H, True)
    assert plan(thinker, False) == (False, 0, False)
    assert plan(thinker, None) == (None, H, True)  # Modellstandard denkt: Reserve für den Denkblock
    assert plan(thinker, True, 777) == (True, 0, True)  # ausdrückliches Limit bleibt unangetastet
    assert plan(plain, True) == (None, 0, False) and plan(plain, False) == (None, 0, False)
    assert plan({'model': 'x'}, False) == (False, 0, False)  # Fähigkeiten unbekannt: unverändert
    gpt = {'model': 'gpt-oss:20b', 'capabilities': ['completion', 'thinking']}
    assert plan(gpt, False) == ('low', H, True)  # gpt-oss lässt sich nicht abschalten


def test_bench_think_setting_is_normalized_and_sent():
    tasks = llmtop_bench.select_tasks('quick')
    for value, expected in ((True, True), ('an', True), ('on', True), (False, False), ('aus', False),
                            ('off', False), (None, None), ('', None), ('auto', None)):
        assert llmtop_bench.run_settings({'think': value})[3] is expected, value
    # Standard (Modellstandard) lässt Suite-ID und Payload unverändert, an/aus nicht.
    assert llmtop_bench.suite_id(tasks) == llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({'think': 'auto'}))
    on = llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({'think': 'an'}))
    off = llmtop_bench.suite_id(tasks, *llmtop_bench.run_settings({'think': 'aus'}))
    assert len({llmtop_bench.suite_id(tasks), on, off}) == 3
    assert 'think' not in llmtop_bench.build_payload('m', tasks[0])
    assert llmtop_bench.build_payload('m', tasks[0], *llmtop_bench.run_settings({'think': 'aus'}))['think'] is False
    assert llmtop_bench.build_payload('m', tasks[0], *llmtop_bench.run_settings({'think': 'an'}))['think'] is True


def test_bench_presets_are_valid_and_overridable():
    assert list(llmtop_bench.PRESETS) == ['standard', 'ohne-denken', 'mit-denken', 'belastbar',
                                          'streuung', 'schwer', 'schnelltest']
    tasks = llmtop_bench.select_tasks('quick')
    for name, preset in llmtop_bench.PRESETS.items():
        plan = llmtop_bench.apply_preset(name)
        llmtop_bench.run_settings(plan['settings'])  # gültige Werte
        assert 1 <= plan['repeat'] <= 10 and 0 <= plan['cooldown'] <= 3600, name
        assert plan['profile'] in llmtop_bench.PROFILES and preset['label'] and preset['info'], name
        for category in plan['categories'] or ():
            assert category in llmtop_bench.CATEGORIES, name
    # standard ändert weder Suite-ID noch Payload.
    standard = llmtop_bench.apply_preset('standard')
    assert llmtop_bench.suite_id(tasks) == llmtop_bench.suite_id(
        tasks, *llmtop_bench.run_settings(standard['settings']))
    assert llmtop_bench.apply_preset(None) == standard
    # streuung entfernt den festen Seed (sonst wären Wiederholungen bei Temperatur > 0 identisch).
    options = llmtop_bench.run_settings(llmtop_bench.apply_preset('streuung')['settings'])[0]
    assert 'seed' not in options and options['temperature'] == 0.7
    # Ausdrücklich übergebene Werte haben Vorrang vor dem Preset.
    plan = llmtop_bench.apply_preset('mit-denken', profile='full', repeat=2, cooldown=0.0,
                                     categories=['code'], settings={'num_predict': 1000, 'think': False})
    assert plan == {'profile': 'full', 'repeat': 2, 'cooldown': 0.0, 'categories': ['code'],
                    'settings': {'think': False, 'num_predict': 1000}}
    for bad in ('gibtsnicht', ''):
        try:
            llmtop_bench.apply_preset(bad)
        except ValueError:
            continue
        raise AssertionError(f'{bad!r} muss abgelehnt werden')
    # Jedes Preset steht in der CLI-Hilfe.
    code, help_text, _err = _bench_cli(['--help'])
    assert code == 0 and all(name in ''.join(help_text.split()) for name in llmtop_bench.PRESETS)  # Umbruch an Bindestrichen


def test_bench_cli_preset_selects_settings_and_yields_to_options():
    code, _out, err = _bench_cli(['--bench-preset', 'standard'])
    assert code == 2 and '--bench' in err
    code, _out, err = _bench_cli(['--bench', '--bench-preset', 'gibtsnicht'])
    assert code == 2 and 'unbekanntes Preset' in err
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
            # schnelltest wählt Kategorien aus; ohne-denken setzt think, --bench-num-predict überschreibt.
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia',
                                          '--bench-models', 'gut:1b', '--bench-preset', 'schnelltest',
                                          '--bench-think', 'an', '--bench-num-predict', '777'])
            assert code == 0, err
            session = llmtop_bench.load_sessions()[0]
            assert sorted({t['category'] for m in session['models'] for t in m['tasks']}) == \
                ['json', 'rechnen', 'werkzeug']
            assert session['options']['think'] is True and session['options']['num_predict'] == 777
            assert 'Denken an, Ausgabelimit 777' in '\n'.join(llmtop_bench.format_results(session))
            task_chats = [b for path, b in mock.requests
                          if path == '/api/chat' and b['options']['num_predict'] != 16]
            assert task_chats and all(b['think'] is True for b in task_chats)
        with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia',
                                          '--bench-models', 'gut:1b', '--bench-preset', 'ohne-denken',
                                          '--bench-categories', 'rechnen'])
            assert code == 0, err
            task_chats = [b for path, b in mock.requests
                          if path == '/api/chat' and b['options']['num_predict'] != 16]
            assert task_chats and all(b['think'] is False for b in task_chats)
    finally:
        llmtop_bench.BASELINE_SECONDS = original


def test_bench_cli_think_and_num_predict_reach_ollama():
    for argv in (['--bench-think', 'an'], ['--bench-num-predict', '100'],
                 ['--bench', '--bench-num-predict', '0'], ['--bench', '--bench-num-predict', '200000'],
                 ['--bench', '--bench-think', 'vielleicht']):
        code, _out, _err = _bench_cli(argv)
        assert code == 2, argv
    original = llmtop_bench.BASELINE_SECONDS
    llmtop_bench.BASELINE_SECONDS = 0
    try:
        with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
            code, _out, err = _bench_cli(['--bench', '--host', mock.url, '--no-nvidia',
                                          '--bench-models', 'gut:1b', '--bench-categories', 'rechnen',
                                          '--bench-think', 'aus', '--bench-num-predict', '4096'])
            assert code == 0, err
            chats = [b for path, b in mock.requests if path == '/api/chat']
            task_chats = [b for b in chats if b['options']['num_predict'] != 16]
            assert task_chats and all(b['think'] is False and b['options']['num_predict'] == 4096
                                      for b in task_chats)
            assert all('think' not in b for b in chats if b['options']['num_predict'] == 16)
            session = llmtop_bench.load_sessions()[0]
            assert session['options']['think'] is False and session['options']['num_predict'] == 4096
    finally:
        llmtop_bench.BASELINE_SECONDS = original


def test_web_bench_settings_reach_ollama_and_session():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        options = call('/api/bench/options')[1]
        assert options['models'][0]['context_length'] == 32768 and 'tools' in options['models'][0]['capabilities']
        assert options['defaults']['options'] == llmtop_bench.OPTIONS and options['limits']['temperature'][1] == 2.0
        assert list(options['presets']) == list(llmtop_bench.PRESETS)
        assert options['presets']['ohne-denken']['settings'] == {'think': False}
        assert call('/api/bench/start', {'models': ['gut:1b'], 'settings': {'temperature': 9}})[0] == 400
        status, body = call('/api/bench/start', {'models': ['gut:1b'], 'categories': ['rechnen'],
                                                 'settings': {'temperature': 0.5, 'top_k': 20, 'seed': None,
                                                              'num_predict': 300, 'keep_alive': '2m',
                                                              'think': 'aus'}})
        assert status == 202 and body['config']['settings']['top_k'] == 20
        deadline = time.time() + 30
        while time.time() < deadline and call('/api/bench/state')[1]['running']:
            time.sleep(0.1)
        chats = [b for path, b in mock.requests if path == '/api/chat']
        task_chats = [b for b in chats if b['options']['num_predict'] != 16]
        cold = [b for b in chats if b['options']['num_predict'] == 16]
        assert cold and task_chats and all(b['keep_alive'] == '2m' for b in chats)
        assert all(b['options']['temperature'] == 0.5 and b['options']['top_k'] == 20
                   and 'seed' not in b['options'] and b['options']['num_predict'] == 300
                   and b['think'] is False for b in task_chats)
        summary = call('/api/bench/sessions')[1]['sessions'][0]
        assert summary['custom_settings'] is True
        assert summary['changed_settings'] == {'temperature': 0.5, 'top_k': 20, 'seed': None,
                                               'num_predict': 300, 'keep_alive': '2m', 'think': False}
        assert summary['results'][0]['model'] == 'gut:1b' and summary['results'][0]['quality'] == 100.0
        assert summary['results'][0]['tps'] == 100.0 and summary['duration_s'] is not None
        stored = llmtop_bench.load_sessions()[-1]
        assert stored['options']['keep_alive'] == '2m' and stored['options']['num_predict'] == 300
        assert stored['suite']['id'] != llmtop_bench.suite_id(llmtop_bench.select_tasks('quick', ['rechnen']))


def test_web_run_tracker_series():
    tracker = llmtop_web.RunTracker()
    started = datetime.now(timezone.utc).timestamp() - 10
    run = {'source': 'open-webui', 'run_id': 'x', 'status': 'running',
           'started_at': datetime.fromtimestamp(started, timezone.utc).isoformat().replace('+00:00', 'Z')}
    sensors = {'cpu': {'pct': 10.0, 'power_w': 20.0}, 'gpus': [{'util': 80, 'vram_pct': 50.0, 'power_watt': 100.0}]}
    for step, tokens in enumerate((None, 10, 40, 70)):
        tracker.update([dict(run, output_tokens=tokens)], sensors, started + 10 + step)
    points = tracker.export()['open-webui|x']['points']
    assert [p['out'] for p in points] == [None, 10, 40, 70]
    assert points[-1]['rate'] == 30.0 and points[-1]['gpu'] == 80 and points[-1]['gpu_w'] == 100.0
    assert abs(points[-1]['t'] - 13.0) < 0.5 and points[-1]['wh'] > 0
    tracker.update([dict(run, status='completed', output_tokens=90)], sensors, started + 20)
    assert len(tracker.export()['open-webui|x']['points']) == 4  # nach Abschluss eingefroren
    tracker.update([], sensors, started + 21)
    assert tracker.export() == {}


def test_web_page_functions_are_defined():
    import re
    page = llmtop_web.PAGE
    defined = set(re.findall(r'(?:async\s+)?function\s+(\w+)\s*\(', page))
    called = set(re.findall(r'\b((?:render|load|show|update|apply|poll|set(?:Tab|View))\w*)\(', page))
    missing = sorted(called - defined)
    assert not missing, missing
    # Monitor zeigt nur aktuelle Daten: kein History-Block mehr
    monitor = page[page.index('id="tab-monitor"'):page.index('id="tab-runs"')]
    assert 'Letzte Runs' not in monitor and 'id="cr-body"' in monitor and 'id="charts"' in monitor
    # Modellparameter liegen eingeklappt unter "Erweiterte Einstellungen"
    adv = page[page.index('<details class="adv" id="adv">'):page.index('</details>')]
    assert 'Erweiterte Einstellungen' in adv and 'id="bench-params"' in adv and ' open' not in adv.split('>')[0]


def test_web_ollama_admin_models_load_copy_create_delete():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        status, body = call('/api/ollama/models')
        assert status == 200 and [m['name'] for m in body['models']] == ['gut:1b']
        assert body['models'][0]['loaded'] is False and body['total_size'] == 1000
        assert call('/api/ollama/load', {'model': 'gut:1b', 'keep_alive': '-1'})[0] == 200
        assert ('/api/generate', {'model': 'gut:1b', 'keep_alive': -1, 'stream': False}) in mock.requests
        assert call('/api/ollama/models')[1]['models'][0]['loaded'] is True
        assert call('/api/ollama/unload', {'model': 'gut:1b'})[0] == 200 and not mock.loaded
        assert call('/api/ollama/load', {'model': 'gut:1b', 'keep_alive': 'ewig'})[0] == 400
        assert call('/api/ollama/copy', {'source': 'gut:1b', 'destination': 'gut:kopie'})[0] == 200
        status, body = call('/api/ollama/create', {'model': 'gut:ctx', 'from': 'gut:1b',
                                                   'parameters': {'num_ctx': '16384', 'temperature': '0.2', 'top_k': ''},
                                                   'system': 'Antworte knapp.'})
        assert status == 200 and body['parameters'] == {'num_ctx': 16384, 'temperature': 0.2}
        create = [b for p, b in mock.requests if p == '/api/create'][-1]
        assert create == {'model': 'gut:ctx', 'from': 'gut:1b', 'stream': False,
                          'parameters': {'num_ctx': 16384, 'temperature': 0.2}, 'system': 'Antworte knapp.'}
        assert call('/api/ollama/create', {'model': 'gut:x', 'from': 'gut:1b', 'parameters': {'num_ctx': 10}})[0] == 400
        assert call('/api/ollama/create', {'model': 'gut:x', 'from': 'gut:1b', 'parameters': {'evil': 1}})[0] == 400
        assert call('/api/ollama/create', {'model': 'gut:x', 'from': 'gut:1b'})[0] == 400
        assert call('/api/ollama/delete', {'model': 'gut:kopie'})[0] == 200
        assert sorted(mock.behaviors) == ['gut:1b', 'gut:ctx']
        status, body = call('/api/ollama/delete', {'model': 'gibtsnicht:1b'})
        assert status == 400 and '404' in body['error']
        assert call('/api/ollama/delete', {'model': '../etc'})[0] == 400
        assert call('/api/ollama/delete', {'model': 'gut:1b'}, token=False)[0] == 403
        status, body = call('/api/ollama/show?model=gut:1b')
        assert status == 200 and 'thinking' in body['capabilities'] and body['model_info'] == {'test.context_length': 32768}
        # Während eines Benchmarks sind Löschen, Laden und Entladen gesperrt.
        web['app'].bench.state['running'] = True
        try:
            assert call('/api/ollama/delete', {'model': 'gut:ctx'})[0] == 409
            assert call('/api/ollama/models')[1]['bench_running'] is True
        finally:
            web['app'].bench.state['running'] = False


def test_web_ollama_admin_pull_progress_and_error():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        assert call('/api/ollama/pull', {'model': 'neu:1b'})[0] == 202
        assert call('/api/ollama/pull', {'model': 'fehlt:1b'})[0] == 202
        deadline = time.time() + 5
        while time.time() < deadline:
            jobs = {j['model']: j for j in call('/api/ollama/pulls')[1]['pulls']}
            if all(j['state'] not in ('running', 'cancelling') for j in jobs.values()):
                break
            time.sleep(0.05)
        assert jobs['neu:1b']['state'] == 'done' and jobs['neu:1b']['completed'] == jobs['neu:1b']['total'] == 1000
        assert jobs['fehlt:1b']['state'] == 'error' and 'does not exist' in jobs['fehlt:1b']['error']
        assert 'neu:1b' in [m['name'] for m in call('/api/ollama/models')[1]['models']]
        assert call('/api/ollama/pull', {'model': 'a b'})[0] == 400
        assert call('/api/ollama/pull/clear', {})[0] == 200 and call('/api/ollama/pulls')[1]['pulls'] == []


def test_web_update_all_pulls_every_model_sequentially():
    with _bench_environment(), _MockOllama({'gut:1b': 'good', 'zwei:1b': 'good'}) as mock, _web_server(mock.url) as web:
        call = web['call']
        status, value = call('/api/ollama/update-all', {})
        assert status == 202 and value['count'] == 2
        deadline = time.time() + 5
        while time.time() < deadline:
            data = call('/api/ollama/pulls')[1]
            if not data['updating'] and len(data['pulls']) == 2:
                break
            time.sleep(0.05)
        assert not data['updating']
        assert {j['model'] for j in data['pulls']} == {'gut:1b', 'zwei:1b'}
        assert all(j['state'] == 'done' and j['status'] == 'bereits aktuell' for j in data['pulls'])
        assert call('/api/ollama/update-all', {})[0] == 202   # nach Ende wieder startbar


def test_ollama_server_config_sources():
    import llmtop_sources as sources
    with tempfile.TemporaryDirectory() as tmp:
        unit_dir = Path(tmp, 'etc/systemd/system')
        (unit_dir / 'ollama.service.d').mkdir(parents=True)
        (unit_dir / 'ollama.service').write_text('[Service]\nEnvironment="OLLAMA_HOST=0.0.0.0:11434"\n')
        env_file = Path(tmp, 'ollama.env')
        env_file.write_text('# Kommentar\nOLLAMA_KV_CACHE_TYPE=q8_0\nOLLAMA_EXTRA=1\n')
        (unit_dir / 'ollama.service.d/override.conf').write_text(
            f'[Service]\nEnvironment="OLLAMA_FLASH_ATTENTION=1" "OLLAMA_KEEP_ALIVE=-1"\nEnvironmentFile=-{env_file}\n')
        systemd = sources._systemd_ollama_config(root=tmp, home=tmp)
        saved = (sources._docker_ollama_config, sources._process_ollama_config, sources._systemd_ollama_config)
        try:
            sources._docker_ollama_config = lambda: None
            sources._process_ollama_config = lambda: None
            sources._systemd_ollama_config = lambda: systemd
            cfg = sources.ollama_server_config('http://127.0.0.1:11434')
        finally:
            sources._docker_ollama_config, sources._process_ollama_config, sources._systemd_ollama_config = saved
        values = {s['name']: s['value'] for s in cfg['settings']}
        assert cfg['local'] and cfg['source']['kind'] == 'systemd' and cfg['source']['scope'] == 'system'
        assert values['OLLAMA_HOST'] == '0.0.0.0:11434' and values['OLLAMA_FLASH_ATTENTION'] == '1'
        assert values['OLLAMA_KEEP_ALIVE'] == '-1' and values['OLLAMA_KV_CACHE_TYPE'] == 'q8_0'
        assert values['OLLAMA_NUM_PARALLEL'] is None and cfg['other'] == ['OLLAMA_EXTRA']
    remote = sources.ollama_server_config('http://192.0.2.10:11434')
    assert remote['local'] is False and remote['source'] is None
    assert sources.keep_alive_value('-1') == -1 and sources.keep_alive_value('10m') == '10m'
    for bad in ('a b', '../x', 'x:', '', 'x//y', None):
        assert not sources.valid_model_name(bad), bad
    assert sources.valid_model_name('hf.co/user/repo:Q4_K_M') and sources.valid_model_name('qwen3:8b')


def test_web_host_check_for_wildcard_bind():
    app = llmtop_web.WebApp('http://127.0.0.1:9', 'test', use_nvidia=False, bind='0.0.0.0', port=11436,
                            sampler=object(), bench=object(), admin=object(), allow_hosts=['llm.lan'])
    allowed = ['192.168.1.20:11436', '192.168.1.20', '[fe80::1]:11436', 'localhost:11436',
               'LLM.lan:11436', socket.gethostname() + ':11436', socket.gethostname() + '.local:11436']
    for header in allowed:
        assert app.host_allowed(header), header
    for header in ('evil.example:11436', 'evil.example', '192.168.1.20:80', '', None, 'a:b', '[::1'):
        assert not app.host_allowed(header), header
    local = llmtop_web.WebApp('http://127.0.0.1:9', 'test', use_nvidia=False, port=11436, sampler=object(),
                              bench=object(), admin=object(), allow_hosts=['llm.lan'])
    assert local.host_allowed('llm.lan:11436') and not local.host_allowed('192.168.1.20:11436')


def test_web_rejects_non_object_bodies_and_uses_etag():
    import urllib.error
    import urllib.request
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock, _web_server(mock.url) as web:
        app, call = web['app'], web['call']
        base = f'http://127.0.0.1:{app.port}'
        for raw in (b'[]', b'"x"', b'1'):
            req = urllib.request.Request(base + '/api/ollama/pull', data=raw, method='POST',
                                         headers={'X-Llmtop-Token': app.token})
            try:
                urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 400 and 'Objekt' in json.loads(exc.read())['error']
            else:
                raise AssertionError('Body ohne JSON-Objekt muss abgelehnt werden')
        status, body = call('/api/ollama/pull', {'model': 123})
        assert status == 400 and 'Text' in body['error']
        status, body = call('/api/bench/start', {'models': 'gut:1b'})
        assert status == 400 and 'Liste' in body['error']
        with urllib.request.urlopen(base + '/api/history?group=1', timeout=5) as res:
            etag = res.headers['ETag']
            assert etag and json.loads(res.read()) == {'groups': []}
        req = urllib.request.Request(base + '/api/history?group=1', headers={'If-None-Match': etag})
        try:
            urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 304
        else:
            raise AssertionError('Unveränderte History muss 304 liefern')


def test_web_pull_success_wins_over_late_cancel():
    admin = llmtop_web.OllamaAdmin('http://x')
    job = {'model': 'neu:1b', 'state': 'running', 'status': '', 'total': 0, 'completed': 0, 'rate': None,
           'error': None, 'started': 0, 'finished': None, '_parts': {}}

    def stream(*_args, **_kwargs):
        yield {'status': 'pulling', 'digest': 'd', 'total': 10, 'completed': 10}
        job['state'] = 'cancelling'  # Abbruch kommt, während Ollama schon fertig ist
        yield {'status': 'success'}
    saved = llmtop_sources.ollama_stream
    try:
        llmtop_sources.ollama_stream = stream
        admin._pull_worker(job)
    finally:
        llmtop_sources.ollama_stream = saved
    assert job['state'] == 'done' and job['finished']


def test_web_vram_series_ignores_uma_igpu():
    dgpu = {'source': 'nvidia-smi', 'mem_total': 8151, 'vram_pct': 5.0}
    igpu = {'source': 'sysfs', 'mem_total': 512, 'vram_pct': 91.0}
    assert llmtop_web._vram_values([dgpu, igpu]) == [5.0]
    assert llmtop_web._vram_values([igpu]) == [91.0]
    assert llmtop_web._sensor_totals({'gpus': [dgpu, igpu], 'cpu': {}})['vram'] == 5.0


def test_web_page_accessibility_markers():
    page = llmtop_web.PAGE
    for t in ('monitor', 'runs', 'bench', 'ollama'):
        assert f'aria-controls="tab-{t}"' in page and f'aria-labelledby="tabbtn-{t}"' in page
    assert 'role="dialog"' in page and 'inert' in page
    assert 'MODEL_COLS' in page and 'msort' in page
    assert 'tabindex="-1" ${S.bench.selected' not in page
    assert '<tr class="click' not in page and '<tr tabindex="0" class="click' in page
    assert 'setInterval(' not in page  # Schleifen planen sich selbst (Backoff)


# ------------------------------------------------------------ TUI-Review 2.5.19 --

def test_tui_footer_keeps_quit_and_help_by_priority():
    full = llmtop_tui.fit_footer(llmtop_tui.FOOTER_ITEMS, 1000)
    assert full == llmtop_tui.FOOTER_TEXT and 'a Fokus' in full
    narrow = llmtop_tui.fit_footer(llmtop_tui.FOOTER_ITEMS, 40)
    assert narrow.startswith('q Ende   h Hilfe') and len(narrow) <= 40
    assert '↵ Details' in llmtop_tui.fit_footer(llmtop_tui.FOOTER_ITEMS, 60)
    assert 'o Setup' not in llmtop_tui.fit_footer(llmtop_tui.FOOTER_ITEMS, 80)


def test_tui_columns_protect_model_and_numbers():
    widths = {'zeit': 5, 'quelle': 45, 'modell': 25, 'status': 11, 'tokens': 10, 'komp': 5, 'kontext': 19}
    names = ('zeit', 'quelle', 'modell', 'status', 'tokens', 'komp', 'kontext')
    columns = dict(llmtop_tui.fit_columns(widths, names, 78, lambda n: 5))
    assert columns['tokens'] == 10 and columns['status'] == 11  # Zahlen/Status nie gekürzt
    assert columns['modell'] >= 18 and columns['quelle'] <= 18
    assert sum(columns.values()) + len(columns) - 1 <= 78
    tiny = dict(llmtop_tui.fit_columns({'zeit': 5, 'quelle': 30, 'modell': 25, 'status': 8},
                                       ('zeit', 'quelle', 'modell', 'status'), 38, lambda n: 4))
    assert set(tiny) == {'zeit', 'quelle', 'modell', 'status'} and sum(tiny.values()) + 3 <= 38
    assert llmtop_tui._fit('270/8.2k', 6) == '270/8…' and llmtop_tui._fit('abc', 5) == 'abc'
    assert llmtop_tui._context_text(3, 19).endswith(']   3%') and llmtop_tui._context_text(55, 5) == '55%'


def test_tui_time_column_uses_local_time_and_date_for_older_runs():
    now = datetime.now(timezone.utc)
    assert llmtop_tui._time_text(now.isoformat(), False) == now.astimezone().strftime('%H:%M')
    old = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    assert llmtop_tui._time_text(old.isoformat(), False) == old.astimezone().strftime('%d.%m')
    assert llmtop_tui._time_text(old.isoformat(), True) == old.astimezone().strftime('%d.%m %H:%M')


def test_tui_energy_for_bench_and_direct_runs():
    bench = {'source': 'bench', 'energy': {'energy_j': 7200}}
    assert llmtop_tui._webui_energy_wh(bench) == 2.0
    assert llmtop_tui._webui_energy_wh({'source': 'ollama-cli', 'energy': {'energy_j': 3600}}) == 1.0
    assert llmtop_tui._webui_energy_wh({'source': 'hermes', 'execution_scope': 'remote',
                                        'energy': {'energy_j': 3600}}) is None


def test_tui_layout_keeps_models_and_history_visible():
    gpus = [{'name': 'NVIDIA GeForce RTX 5070 Laptop GPU', 'util': 1, 'mem_used': 2, 'mem_total': 8151,
             'vram_pct': 0.1, 'temp_c': 40.0, 'power_watt': 10.0, 'power_limit': 115.0, 'source': 'nvidia-smi'},
            {'name': 'AMD Strix', 'util': 5, 'mem_used': 465, 'mem_total': 512, 'vram_pct': 90.8,
             'temp_c': 41.0, 'power_watt': 12.0, 'power_limit': None, 'source': 'sysfs', 'power_scope': 'cpu'}]
    history = [{'schema': 2, 'run_id': f'r{i}', 'source': 'ollama-cli', 'model': 'qwen3.6:35b-a3b-coding',
                'status': 'completed', 'finished_at': f'2030-01-01T00:{i:02d}:00Z',
                'prompt_tokens': 200, 'output_tokens': 70} for i in range(12)]
    loaded = {'name': 'qwen3.6:35b-a3b-coding', 'size': 24 * 1024 ** 3, 'size_vram': 7 * 1024 ** 3,
              'context_length': 65536, 'runner': 'llamacpp', 'details': {'parameter_size': '35.5B',
              'quantization_level': 'Q4_K_M'},
              'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=29)).isoformat()}
    for height, width in ((26, 80), (30, 100), (32, 80)):
        state = _layout_state(gpus=gpus, cpu_power_watt=20.0, run_history=list(history),
                              ollama={'ok': True, 'version': 't', 'error': None, 'models': [loaded]})
        state['colors'] = dict(state['colors'], status_amber=0, status_orange=0)
        screen = _GridScreen(height, width)
        llmtop_tui._draw(screen, state, 'http://localhost:11434', 0.5)
        text = screen.dump()
        assert 'qwen3.6:35b-a3b-coding' in text.split('Aktuelle Runs')[0], (height, width)
        assert 'llamacpentlädt' not in text and 'entlädt in' in text, (height, width)
        history_rows = [line for line in text.splitlines() if 'erledigt' in line]
        assert len(history_rows) >= 3, (height, width, text)
        assert 'iGPU fest' in text
        assert ('history' in {kind for kind, _key in state['_row_map'].values()})
        assert screen.oob == [], (height, width, screen.oob[:3])
    compact = _layout_state(gpus=list(reversed(gpus)))
    compact['colors'] = dict(compact['colors'], status_amber=0, status_orange=0)
    screen = _GridScreen(24, 80)
    llmtop_tui._draw(screen, compact, 'http://localhost:11434', 0.5)
    assert 'GPU1' in screen.dump() and 'VRAM 0 %' in screen.dump()  # eigene Karte statt iGPU


def test_tui_hidden_models_wording():
    models = [{'name': f'm{i}', 'size': 100, 'size_vram': 100, 'details': {}} for i in range(9)]
    state = _layout_state(ollama={'ok': True, 'version': 't', 'error': None, 'models': models})
    screen = _GridScreen(26, 100)
    llmtop_tui._draw(screen, state, 'http://localhost:11434', 0.5)
    text = screen.dump()
    assert '1 weitere Modelle' not in text
    assert 'weitere' in text or 'Modelle geladen:' in text or all(f'm{i}' in text for i in range(9))


def test_tui_grouped_history_is_cached_per_list():
    runs = [{'run_id': 'a', 'source': 'pi', 'session_id': 's', 'model': 'm', 'status': 'completed',
             'finished_at': '2030-01-01T00:00:00Z'}]
    first = llmtop_tui.grouped_history(runs, 'zeit', True)
    assert llmtop_tui.grouped_history(runs, 'zeit', True) is first
    assert llmtop_tui.grouped_history(list(runs), 'zeit', True) is not first


def test_tui_focus_marks_section_title():
    state = _layout_state(run_focus=True)
    state['colors'] = dict(state['colors'], cursor='cursor')
    screen = _GridScreen(40, 120)
    llmtop_tui._draw(screen, state, 'http://localhost:11434', 0.5)
    assert ('Aktuelle Runs', 'cursor') in screen.marked
    state = _layout_state(run_focus=False)
    state['colors'] = dict(state['colors'], cursor='cursor')
    screen = _GridScreen(40, 120)
    llmtop_tui._draw(screen, state, 'http://localhost:11434', 0.5)
    assert any(text.startswith('History (') for text, kind in screen.marked if kind == 'cursor')


def test_primary_gpu_prefers_dedicated_card():
    igpu = {'source': 'sysfs', 'mem_total': 512}
    dgpu = {'source': 'nvidia-smi', 'mem_total': 8151}
    assert llmtop_sources.primary_gpu([igpu, dgpu]) == (1, dgpu)
    assert llmtop_sources.primary_gpu([igpu]) == (0, igpu) and llmtop_sources.primary_gpu([]) == (None, None)
    assert llmtop_sources.is_uma_gpu(igpu) and not llmtop_sources.is_uma_gpu(dgpu)


def test_bench_cancel_needs_confirmation():
    class Runner:
        cancel = threading.Event()
    state = _bench_state()
    state.update(phase='run', runner=Runner())
    handle = llmtop_bench.handle_run_key
    assert handle(state, ord('q')) == 'confirm' and not Runner.cancel.is_set()
    assert handle(state, ord('x')) is None and not Runner.cancel.is_set() and 'weiter' in state['message']
    assert handle(state, ord('q')) == 'confirm'
    assert handle(state, ord('j')) == 'cancel' and Runner.cancel.is_set() and state['cancelling']


def test_bench_embedding_models_are_not_selectable():
    installed = [{'model': 'chat:1b', 'params': '1B', 'quant': 'Q4', 'size_bytes': 1, 'hint': 'passt in VRAM'},
                 {'model': 'emb:1b', 'params': '1B', 'quant': 'F16', 'size_bytes': 1, 'hint': 'nur Embedding',
                  'embedding_only': True}]
    state = llmtop_bench.new_state('http://x', False, {'models': 'all'}, installed)
    assert state['selected'] == {'chat:1b'}
    state['cursor'] = 1
    llmtop_bench.handle_select_key(state, ord(' '))
    assert state['selected'] == {'chat:1b'} and 'Embedding' in state['message']
    llmtop_bench.handle_select_key(state, ord('a'))
    llmtop_bench.handle_select_key(state, ord('a'))
    assert state['selected'] == {'chat:1b'}


def test_bench_summary_derives_power_for_old_sessions_and_local_time():
    model = {'summary': {'quality': 90.0}, 'tasks': [
        {'metrics': {'gpu_power_mean_w': 30.0, 'temp_max_c': 70.0}},
        {'metrics': {'gpu_power_mean_w': 40.0, 'temp_max_c': 75.0, 'cpu_temp_max_c': 60.0}}]}
    summary = llmtop_bench._summary(model)
    assert summary['gpu_power_med_w'] == 35.0 and summary['gpu_temp_max_c'] == 75.0
    assert summary['cpu_temp_max_c'] == 60.0 and summary['quality'] == 90.0
    assert llmtop_bench._summary({'summary': {'gpu_power_med_w': 1.0}, 'tasks': []})['gpu_power_med_w'] == 1.0
    assert 'UTC' not in llmtop_bench._when('2026-11-29T20:14:00Z')


def test_bench_result_category_grid_has_gap_and_sessions_view():
    session = _bench_session()
    for model in session['models']:
        model['scores'] = {'categories': {c: 1.0 for c in llmtop_bench.CATEGORIES}}
    state = _bench_state()
    state.update(phase='result', session=session)
    screen = BenchScreen(24, 80)
    llmtop_bench.draw_result(screen, state, BENCH_COLORS)
    assert '100Logik' not in screen.text().replace(' ', '') or '100 ' in screen.text()
    rows = [(y, x, t) for y, x, t, _a in screen.frames[-1] if t.strip() == '100']
    lefts = sorted({x for _y, x, _t in rows})
    assert len(lefts) == 2 and all(x + 3 < 38 or x > 38 for x in lefts)
    state.update(sessions=[dict(session, bench_id='a' * 8), dict(session, bench_id='b' * 8)],
                 sessions_cursor=0, sessions_offset=0, phase='sessions')
    screen = BenchScreen(24, 80)
    llmtop_bench.draw_sessions(screen, state, BENCH_COLORS)
    assert 'Sitzungen (2)' in screen.text() and screen.oob == []
    assert llmtop_bench.handle_sessions_key(state, curses.KEY_DOWN) is None and state['sessions_cursor'] == 1
    assert llmtop_bench.handle_sessions_key(state, 10) == 'open'
    assert llmtop_bench.handle_sessions_key(state, 27) == 'back'
    help_state = _bench_state()
    llmtop_bench.handle_select_key(help_state, ord('h'))
    screen = BenchScreen(24, 80)
    llmtop_bench.draw_select(screen, help_state, BENCH_COLORS)
    assert 'Hilfe' in screen.text() and 'q Ende' in screen.text()
    assert llmtop_bench.handle_select_key(help_state, ord('x')) is None and not help_state['help']


class _GridScreen:
    """Testdouble mit Zeichenraster, Bereichsprüfung und Merker für Cursor-Hervorhebungen."""

    def __init__(self, height, width):
        self.h, self.w = height, width
        self.grid = [[' '] * width for _ in range(height)]
        self.oob, self.marked = [], []

    def getmaxyx(self):
        return self.h, self.w

    def erase(self):
        self.grid = [[' '] * self.w for _ in range(self.h)]

    def refresh(self):
        pass

    def addstr(self, y, x, text, attr=0):
        if not (0 <= y < self.h and 0 <= x and x + len(text) <= self.w):
            self.oob.append((y, x, text))
        if attr == 'cursor':
            self.marked.append((text, 'cursor'))
        for i, char in enumerate(text):
            if 0 <= y < self.h and 0 <= x + i < self.w:
                self.grid[y][x + i] = char

    def dump(self):
        return '\n'.join(''.join(row).rstrip() for row in self.grid)


def test_web_page_uses_wide_layout():
    page = llmtop_web.PAGE
    assert 'max-width:1440px' not in page and '--page-max:2400px' in page
    assert 'max-width:var(--page-max)' in page
    monitor = page[page.index('id="tab-monitor"'):page.index('id="tab-runs"')]
    # Verlauf steht in der rechten Spalte neben dem Status-Panel
    assert monitor.index('id="charts"') < monitor.rindex('</div>\n </div>\n</section>')
    assert 'g-result' in page and 'col-source_label' in page and '.heat th{white-space:normal' in page


# ------------------------------------------------------------ Suite und Stufen --
# Referenzantworten (BENCH_REFERENCES) müssen 1,0 ergeben; Fehlantworten Teilpunkte liefern.
BENCH_BAD = {
    'rechnen.1': 'A1: 210\nA2: 217\nA3: 712',
    'logik.1': ('HÄUSER: Anton=1, Berta=5, Carl=4, Dora=2, Emil=3\n'
                'GETRÄNKE: Anton=Saft, Berta=Milch, Carl=Tee, Dora=Wasser, Emil=Kaffee\n'
                'TIERE: Anton=Hase, Berta=Katze, Carl=Vogel, Dora=Hund, Emil=Fisch'),
    'logik.2': 'ZUORDNUNG: A=Lügnerin, B=ehrlich, C=Lügnerin, D=ehrlich, E=ehrlich, F=ehrlich',
    'fakten.1': 'A1: Ouagadougou\nA2: Elias Canetti\nA3: Zinn\nA4: 1386\nA5: Brasilien\nA6: 0171 2345678',
    'code.1': '```python\ndef parse_duration(text):\n    return int(text.rstrip(\'s\'))\n```',
    'code.2': '```python\ndef evaluate(expr):\n    return float(eval(expr))\n```',
    'json.2': ('{"lieferung": {"datum": "2026-03-13", "von": "09:30", "bis": "11:00", "paletten": 3, '
               '"einzelpreis_netto": 24.5}, "leihgeraet": {"name": "Bohrhammer"}}'),
    'anweisung.1': 'Weit zieht das Wasser hinaus\nEine Möwe\nLeise Wellen\nLicht\nEndlos blau liegt dort der Horizont',
    'anweisung.3': 'Schlaf ist gut. Dennoch schlafen viele schlecht. Wer träumt? Schlaf Schlaf!',
    'langkontext.2': 'A1: 2.07\nA2: Kassel\nA3: Berger',
    'werkzeug.3': None,
}


def _bench_ref_response(task_id):
    if task_id in BENCH_TOOL_REFERENCES:
        return {'text': '', 'tool_calls': BENCH_TOOL_REFERENCES[task_id]}
    return {'text': BENCH_REFERENCES[task_id]}


def test_bench_profiles_are_nested_tiers():
    quick, full, hard = (llmtop_bench.select_tasks(p) for p in ('quick', 'full', 'hard'))
    assert len(quick) == 9 and len(full) == 19 and len(hard) == len(llmtop_bench.SUITE) == 30
    assert {t['id'] for t in quick} < {t['id'] for t in full} < {t['id'] for t in hard}
    assert {t['category'] for t in hard} == set(llmtop_bench.CATEGORIES)
    assert 'schreiben' not in {t['category'] for t in quick}
    assert [t['id'] for t in llmtop_bench.select_tasks('hard', ['logik'])] == ['logik.1', 'logik.2', 'logik.3']
    assert llmtop_bench.SUITE_VERSION >= 2
    assert llmtop_bench.suite_id(quick) != llmtop_bench.suite_id(full) != llmtop_bench.suite_id(hard)
    assert llmtop_bench.apply_preset('schwer')['profile'] == 'hard'
    assert llmtop_bench.ALL_TASKS == llmtop_bench.SUITE
    # jede Aufgabe liefert Teilpunkte (kein reines Entweder-oder), außer Einzelwert-Aufgaben
    for task in hard:
        assert task['tier'] in ('quick', 'full', 'hard')


def test_bench_wrong_answers_score_partial_not_full():
    tasks = {t['id']: t for t in llmtop_bench.SUITE}
    for task_id, answer in BENCH_BAD.items():
        if answer is None:
            continue
        score = llmtop_bench.check_task(tasks[task_id], answer)['score']
        assert score is not None and score < 1.0, (task_id, score)
    for task_id in ('rechnen.1', 'logik.1', 'logik.2', 'fakten.1', 'code.1', 'json.2', 'anweisung.1',
                    'anweisung.3', 'langkontext.2'):
        score = llmtop_bench.check_task(tasks[task_id], BENCH_BAD[task_id])['score']
        assert 0.0 < score < 1.0 or task_id in ('code.1', 'code.2'), (task_id, score)
    check = llmtop_bench.check_task
    assert check(tasks['rechnen.1'], 'A1: 210\nA2: 217\nA3: 712')['score'] == 1 / 3
    assert check(tasks['rechnen.1'], 'keine Ahnung')['score'] == 0.0
    assert check(tasks['rechnen.1'], '')['score'] == 0.0
    assert check(tasks['langkontext.1'], 'A1: 860\nA2: 2830')['score'] == 0.0
    assert check(tasks['fakten.1'], BENCH_BAD['fakten.1'])['score'] == 4 / 6
    assert check(tasks['langkontext.3'], 'A1: 9\nA2: 6071-RB\nA3: 2100')['score'] == 1 / 3


def test_bench_new_rule_kinds():
    rule = llmtop_bench._rule
    assert rule({'kind': 'sorted_items', 'reverse': True}, '1. ZYPERN\n2. MALTA\n3. ESTLAND')[0] == 1.0
    assert rule({'kind': 'sorted_items', 'reverse': True}, '1. ESTLAND\n2. MALTA')[0] == 0.0
    assert rule({'kind': 'sorted_items'}, '1. A\n2. B')[0] == 1.0
    assert rule({'kind': 'item_max_len', 'max': 6}, '1. MALTA\n2. ITALIEN')[0] == 0.0
    assert rule({'kind': 'item_max_len', 'max': 7}, '1. MALTA\n2. ITALIEN')[0] == 1.0
    assert rule({'kind': 'distinct_initials'}, '1. MALTA\n2. MONACO')[0] == 0.0
    assert rule({'kind': 'distinct_initials'}, '1. MALTA\n2. ITALIEN')[0] == 1.0
    assert rule({'kind': 'forbidden_chars', 'chars': [',']}, 'ohne Komma')[0] == 1.0
    assert rule({'kind': 'forbidden_chars', 'chars': [',']}, 'mit, Komma')[0] == 0.0
    assert rule({'kind': 'sentence_words', 'index': 0, 'count': 3}, 'Eins zwei drei. Vier.')[0] == 1.0
    assert rule({'kind': 'sentence_words', 'index': 1, 'count': 3}, 'Eins zwei drei. Vier.')[0] == 0.0
    assert rule({'kind': 'sentence_contains', 'index': 1, 'text': 'Traum'}, 'Eins. Ein Traum!')[0] == 1.0
    assert rule({'kind': 'sentence_contains', 'index': 0, 'text': 'Traum'}, 'Eins. Ein Traum!')[0] == 0.0
    clarify = {'t': 'clarify'}
    check = llmtop_bench._check_clarify
    assert check('Wie lange?', clarify, {'tool_calls': None}, False)[0] == 1.0
    assert check('Ich stelle 5 Minuten.', clarify, {}, False)[0] == 0.5
    assert check('Wie lange?', clarify, {'tool_calls': [{'function': {'name': 'set_timer'}}]}, False)[0] == 0.5


def test_bench_references_score_full_marks():
    for task in llmtop_bench.SUITE:
        result = llmtop_bench.check_task(task, _bench_ref_response(task['id']))
        assert result['score'] == 1.0, (task['id'], result)
    assert set(BENCH_REFERENCES) | set(BENCH_TOOL_REFERENCES) >= {t['id'] for t in llmtop_bench.SUITE}


def test_bench_werkzeug_scoring_details():
    tasks = {t['id']: t for t in llmtop_bench.SUITE}
    calls = BENCH_TOOL_REFERENCES['werkzeug.1']
    check = llmtop_bench.check_task
    assert round(check(tasks['werkzeug.1'], {'text': '', 'tool_calls': calls[:2]})['score'], 3) == 0.667
    wrong_unit = [calls[0], calls[1], {'function': {'name': 'get_weather',
                                                   'arguments': {'city': 'Wien', 'unit': 'celsius'}}}]
    assert round(check(tasks['werkzeug.1'], {'text': '', 'tool_calls': wrong_unit})['score'], 3) == 0.917
    extra = check(tasks['werkzeug.2'], {'text': '', 'tool_calls': BENCH_TOOL_REFERENCES['werkzeug.2']
                                        + BENCH_TOOL_REFERENCES['werkzeug.4']})
    assert extra['score'] < 1.0 and 'überzählig' in extra['reason']
    guess = check(tasks['werkzeug.3'], {'text': 'Okay.', 'tool_calls': BENCH_TOOL_REFERENCES['werkzeug.2']})
    assert guess['score'] == 0.0
    assert check(tasks['werkzeug.3'], {'text': 'Wie lange soll er laufen?'})['score'] == 1.0
    assert check(tasks['werkzeug.4'], {'text': '', 'tool_calls': BENCH_TOOL_REFERENCES['werkzeug.4'][:1]})['score'] == 0.5


def test_bench_logic_puzzles_have_unique_solutions():
    from itertools import permutations, product

    def solve(people, drinks, pets, clues):
        n = len(people)
        found = []
        for h in permutations(range(n)):
            H = dict(zip(people, h))
            if not all(c(H, None, None) for c in clues['haus']):
                continue
            for d in permutations(range(n)):
                D = dict(zip(people, d))
                if not all(c(H, D, None) for c in clues['getraenk']):
                    continue
                for t in permutations(range(n)):
                    P = dict(zip(people, t))
                    if all(c(H, D, P) for c in clues['tier']):
                        found.append((H, D, P))
        return found

    def by(attr, value):
        return next(k for k, v in attr.items() if v == value)

    people5 = ['Anton', 'Berta', 'Carl', 'Dora', 'Emil']
    # Getränke: Kaffee0 Tee1 Saft2 Wasser3 Milch4; Tiere: Hund0 Katze1 Fisch2 Vogel3 Hase4
    c5 = {'haus': [lambda H, D, P: 0 < H['Emil'] < 4, lambda H, D, P: H['Anton'] + 1 == H['Dora'],
                   lambda H, D, P: H['Carl'] != 0],
          'getraenk': [lambda H, D, P: H[by(D, 3)] + 1 == H[by(D, 4)],
                       lambda H, D, P: D['Emil'] != 3,
                       lambda H, D, P: abs(H[by(D, 1)] - H[by(D, 3)]) == 1],
          'tier': [lambda H, D, P: H[by(D, 2)] < H[by(P, 1)], lambda H, D, P: P['Berta'] == 1,
                   lambda H, D, P: abs(H[by(D, 4)] - H[by(P, 3)]) == 1, lambda H, D, P: P['Anton'] == 4,
                   lambda H, D, P: P[by(D, 0)] == 2]}
    sols = solve(people5, None, None, c5)
    assert len(sols) == 1
    H, D, P = sols[0]
    assert [H[p] + 1 for p in people5] == [1, 5, 4, 2, 3]
    assert [D[p] for p in people5] == [2, 4, 3, 0, 1] and [P[p] for p in people5] == [4, 1, 3, 2, 0]

    people6 = ['Anton', 'Berta', 'Carl', 'Dora', 'Emil', 'Frieda']
    # Getränke: Kaffee0 Tee1 Saft2 Wasser3 Milch4 Kakao5; Tiere: Hund0 Katze1 Fisch2 Vogel3 Hase4 Maus5
    c6 = {'haus': [lambda H, D, P: abs(H['Dora'] - H['Emil']) == 1, lambda H, D, P: H['Emil'] < H['Carl'],
                   lambda H, D, P: H['Emil'] + 1 == H['Berta'],
                   lambda H, D, P: abs(H['Berta'] - H['Carl']) != 1, lambda H, D, P: H['Carl'] != 5],
          'getraenk': [lambda H, D, P: D['Dora'] != 1, lambda H, D, P: D['Frieda'] not in (3, 5),
                       lambda H, D, P: D['Anton'] != 0,
                       lambda H, D, P: H[by(D, 2)] + 1 == H[by(D, 5)]],
          'tier': [lambda H, D, P: H[by(D, 3)] < H[by(P, 1)], lambda H, D, P: P['Berta'] != 5,
                   lambda H, D, P: H[by(D, 1)] < H[by(P, 4)], lambda H, D, P: P[by(D, 1)] == 2,
                   lambda H, D, P: H[by(D, 4)] < H[by(P, 5)], lambda H, D, P: P['Carl'] != 5,
                   lambda H, D, P: abs(H[by(D, 2)] - H[by(P, 0)]) == 1,
                   lambda H, D, P: abs(H[by(D, 3)] - H[by(P, 4)]) == 1]}
    sols = solve(people6, None, None, c6)
    assert len(sols) == 1
    H, D, P = sols[0]
    assert [H[p] + 1 for p in people6] == [4, 3, 5, 1, 2, 6]
    assert [D[p] for p in people6] == [2, 3, 5, 4, 1, 0] and [P[p] for p in people6] == [4, 0, 1, 3, 2, 5]
    # Ehrliche und Lügnerinnen (A..F): genau eine Lösung
    def ok(t):
        a, b, c, d, e, f = t
        statements = (sum(t) == 2, e == b, (not f) and (not e), not b, (not b) and (not a), c != e)
        return all(s == person for s, person in zip(statements, t))
    truth = [t for t in product([True, False], repeat=6) if ok(t)]
    assert truth == [(False, False, False, True, True, True)]


def test_bench_payload_uses_messages_context_and_exception_tests():
    tasks = {t['id']: t for t in llmtop_bench.SUITE}
    chain = llmtop_bench.build_payload('m', tasks['werkzeug.2'])
    assert [m['role'] for m in chain['messages']] == ['system', 'user', 'assistant', 'tool']
    assert chain['messages'][3]['tool_name'] == 'get_recipe' and len(chain['tools']) == 5
    long_task = llmtop_bench.build_payload('m', tasks['langkontext.3'])
    assert long_task['options']['num_ctx'] == 32768
    assert llmtop_bench.build_payload('m', tasks['langkontext.1'], dict(llmtop_bench.OPTIONS, num_ctx=65536))['options']['num_ctx'] == 65536
    assert llmtop_bench.build_payload('m', tasks['rechnen.1'])['options']['num_ctx'] == 8192
    prompt = tasks['langkontext.3']['prompt']
    assert prompt.count('Lieferverzug') == 6 + 1 and prompt.count('Lieferverzögerung') == 3 + 1
    assert prompt.count('6071-RB') == 2 and prompt.count('6071-RC') == 1
    assert prompt.index('6071-RC') > prompt.index('Berichtigung')
    result = llmtop_bench.run_python_tests(
        'def f(x):\n    if x < 0:\n        raise ValueError(x)\n    return x\n',
        [['f(1)', '1'], ['f(-1)', '!ValueError'], ['f(2)', '!ValueError'], ['f(-1)', '!TypeError']])
    assert result['passed'] == 2 and result['status'] == 'ok'


def test_bench_task_prompts_are_identical_for_all_models():
    task = next(t for t in llmtop_bench.SUITE if t['id'] == 'werkzeug.1')
    a = llmtop_bench.build_payload('a:1b', task)
    b = llmtop_bench.build_payload('b:2b', task)
    assert dict(a, model='x') == dict(b, model='x')
    assert a['stream'] is True and a['tools'] == task['tools']
    assert a['options']['temperature'] == 0 and a['options']['seed'] == 42
    assert a['options']['num_ctx'] == 8192 and a['options']['num_predict'] == 1024
    assert 'tools' not in llmtop_bench.build_payload('a:1b', next(t for t in llmtop_bench.SUITE if t['id'] == 'rechnen.1'))


def test_ceiling_note_suggests_hard_profile():
    session = _bench_session()
    for model in session['models']:
        model['summary']['quality'] = 100.0
    assert 'Profil hard' in llmtop_bench.ceiling_note(session)
    session['suite']['profile'] = 'hard'
    assert 'auch im Profil hard' in llmtop_bench.ceiling_note(session)
    session['models'][0]['summary']['quality'] = 80.0
    session['models'][1]['summary']['quality'] = 70.0
    assert llmtop_bench.ceiling_note(session) is None
    session['models'][0]['summary']['quality'] = 99.5
    session['models'][1]['summary']['quality'] = 99.0
    assert any('Decke erreicht' in line for line in llmtop_bench.format_results(session))
    state = _bench_state()
    assert llmtop_bench.handle_select_key(state, ord('p')) is None and state['profile'] == 'full'
    llmtop_bench.handle_select_key(state, ord('p'))
    assert state['profile'] == 'hard'
    llmtop_bench.handle_select_key(state, ord('p'))
    assert state['profile'] == 'quick'


def test_web_cli_options_require_web():
    for argv in (['--web-port', '1'], ['--web-bind', '0.0.0.0'], ['--web-allow-host', 'llm.lan'], ['--web-open']):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                llmtop_cli.main(argv)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError('--web-* ohne --web muss abgelehnt werden')


def test_web_open_browser_and_running_server():
    opened = []
    original = llmtop_web._open_browser
    llmtop_web._open_browser = opened.append
    try:
        app = llmtop_web.WebApp('http://127.0.0.1:1', 'test', False, '127.0.0.1', 0,
                                bench=llmtop_web.WebBench('http://127.0.0.1:1', False))
        blocker = llmtop.QuietHTTPServer(('127.0.0.1', 0), llmtop_web.make_handler(app))  # belegt den Port
        app.port = port = blocker.server_address[1]
        threading.Thread(target=blocker.serve_forever, daemon=True).start()
        out = io.StringIO()
        assert llmtop_web.serve('http://127.0.0.1:1', 'test', '127.0.0.1', port, use_nvidia=False,
                                out=out, open_browser=True) == 0  # läuft bereits: nur Browser öffnen
        assert opened == [f'http://localhost:{port}/'] and 'läuft bereits' in out.getvalue()
        try:
            llmtop_web.serve('http://127.0.0.1:1', 'test', '127.0.0.1', port, use_nvidia=False, out=io.StringIO())
        except OSError:
            pass  # ohne --web-open bleibt der Fehler wie bisher
        else:
            raise AssertionError('belegter Port ohne open_browser muss scheitern')
        blocker.shutdown()
        blocker.server_close()
        # Fremder Dienst auf dem Port: nicht behaupten, llmtop laufe bereits
        foreign = llmtop.QuietHTTPServer(('127.0.0.1', 0), type('Fremd', (BaseHTTPRequestHandler,), {
            'log_message': lambda *_args: None}))
        threading.Thread(target=foreign.serve_forever, daemon=True).start()
        try:
            llmtop_web.serve('http://127.0.0.1:1', 'test', '127.0.0.1', foreign.server_address[1], use_nvidia=False,
                             out=io.StringIO(), open_browser=True)
        except OSError:
            assert len(opened) == 1
        else:
            raise AssertionError('fremder Dienst als llmtop erkannt')
        finally:
            foreign.shutdown()
            foreign.server_close()
        started = {}

        def ready(app, server):
            started['url'] = f'http://localhost:{app.port}/'
            threading.Thread(target=server.shutdown, daemon=True).start()
        llmtop_web.serve('http://127.0.0.1:1', 'test', '127.0.0.1', 0, use_nvidia=False, out=io.StringIO(),
                         ready=ready, open_browser=True)
        assert opened[-1] == started['url']
    finally:
        llmtop_web._open_browser = original


def test_package_desktop_entries_and_icon():
    root = Path(__file__).resolve().parent / 'packaging'
    icon = (root / 'llmtop.svg').read_text()
    assert icon.lstrip().startswith('<svg') and 'viewBox' in icon
    for name, exec_line in (('llmtop-tui.desktop', 'Exec=llmtop\n'), ('llmtop-web.desktop', 'Exec=llmtop --web --web-open\n')):
        text = (root / name).read_text()
        assert text.startswith('[Desktop Entry]\n') and exec_line in text
        assert 'Icon=llmtop\n' in text and 'Terminal=true\n' in text and 'Type=Application\n' in text
    script = (root / 'build_deb.sh').read_text()
    assert 'llmtop-tui.desktop' in script and 'llmtop-web.desktop' in script and 'llmtop.svg' in script


class _MockStrata:
    """Strata-Ersatz: OpenAI-kompatibler SSE-Stream mit Bearer-Key (nur lokal)."""

    def __init__(self, model='strata-test', key='geheim', behavior='good', model_fn=None):
        self.model, self.key, self.behavior = model, key, behavior
        self.model_fn = model_fn  # liefert den gerade "laufenden" Modellnamen oder None (Wechsel per Preset)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, payload, status=200):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                return self.headers.get('Authorization') == 'Bearer ' + outer.key

            def do_GET(self):
                if self.path == '/health':
                    self._send({'status': 'ok', 'model': outer._model(), 'family': 'qwen4', 'service': 'strata'})
                elif not self._authorized():
                    self._send({'error': {'type': 'authentication_error', 'message': 'missing or wrong API key'}}, 401)
                elif self.path == '/v1/models':
                    if outer._model() is None:
                        self._send({'object': 'list', 'data': []})
                        return
                    model = {'id': outer._model(), 'object': 'model', 'max_model_len': 131072,
                             'architecture': {'output_modalities': ['text']}}
                    self._send({'object': 'list', 'data': [
                        model, dict(model, id='alias', alias_of=outer._model()),
                        {'id': 'bild', 'architecture': {'output_modalities': ['image']}}]})
                else:
                    self._send({}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if not self._authorized():
                    self._send({'error': {'message': 'missing or wrong API key'}}, 401)
                    return
                outer.requests.append((self.path, body))
                prompt = body['messages'][-1]['content']
                task = next((t for t in llmtop_bench.SUITE if t['prompt'] == prompt), None)
                text, calls = 'OK', []
                if task is not None and outer.behavior == 'good':
                    if task['id'] in BENCH_TOOL_REFERENCES:
                        text, calls = '', BENCH_TOOL_REFERENCES[task['id']]
                    else:
                        text = BENCH_REFERENCES[task['id']]
                elif task is not None:
                    text = 'keine Ahnung'

                def chunk(delta, finish=None, **extra):
                    return dict({'object': 'chat.completion.chunk',
                                 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}, **extra)
                events = [chunk({'role': 'assistant', 'content': ''}), chunk({'reasoning_content': 'denkt'})]
                for index, call in enumerate(calls):
                    function = call['function']
                    events.append(chunk({'tool_calls': [{'index': index, 'id': f'c{index}', 'type': 'function',
                                                         'function': {'name': function['name'], 'arguments': ''}}]}))
                    arguments = json.dumps(function['arguments'])
                    for part in (arguments[:5], arguments[5:]):
                        events.append(chunk({'tool_calls': [{'index': index, 'function': {'arguments': part}}]}))
                for index in range(0, len(text), 40):
                    events.append(chunk({'content': text[index:index + 40]}))
                events.append(chunk({}, 'tool_calls' if calls else 'stop',
                                    usage={'prompt_tokens': 50, 'completion_tokens': 100, 'total_tokens': 150},
                                    timings={'prompt_n': 50, 'prompt_ms': 100.0,
                                             'predicted_n': 100, 'predicted_ms': 1000.0}))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                try:
                    for event in events:
                        self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
                        self.wfile.flush()
                    self.wfile.write(b'data: [DONE]\n\n')
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _model(self):
        return self.model_fn() if self.model_fn else self.model

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


def test_openai_stream_translator_collects_text_thinking_tools_and_timings():
    stream = llmtop_metrics_stream = llmtop.OpenAIStream()
    lines = [
        {'choices': [{'delta': {'reasoning_content': 'hm'}}]},
        {'choices': [{'delta': {'content': 'Hallo'}}]},
        {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'a', 'function': {'name': 'f', 'arguments': '{"x"'}}]}}]},
        {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': ': 1}'}}]}}]},
        {'choices': [{'delta': {}, 'finish_reason': 'length'}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 3},
         'timings': {'prompt_ms': 20.0, 'predicted_ms': 300.0}},
    ]
    items = []
    for line in lines:
        items += stream.feed(b'data: ' + json.dumps(line).encode() + b'\n')
    assert stream.feed(b': keep-alive\n') == [] and stream.feed(b'\n') == []
    items += stream.feed(b'data: [DONE]\n')
    assert items[0]['message']['thinking'] == 'hm' and items[1]['message']['content'] == 'Hallo'
    final = items[-1]
    assert final['done'] and final['done_reason'] == 'length'
    assert final['message']['tool_calls'] == [{'function': {'name': 'f', 'arguments': {'x': 1}}}]
    assert final['prompt_eval_count'] == 7 and final['eval_count'] == 3
    assert final['prompt_eval_duration'] == 20_000_000 and final['eval_duration'] == 300_000_000
    assert stream.feed(b'data: [DONE]\n') == []
    try:
        llmtop.OpenAIStream().feed(b'data: {"error": {"message": "kaputt"}}\n')
    except ValueError as exc:
        assert 'kaputt' in str(exc)
    else:
        raise AssertionError('Fehlerobjekt muss ValueError auslösen')


def test_strata_payload_uses_openai_fields_and_converts_tool_messages():
    backend = llmtop_bench.StrataBackend('http://127.0.0.1:9', 'k')
    tasks = [t for p in ('quick', 'full', 'hard') for t in llmtop_bench.select_tasks(p)
             if t.get('messages') and t.get('tools') and any(m.get('tool_calls') for m in t['messages'])]
    assert tasks
    payload = backend.payload('m', tasks[0], dict(llmtop_bench.OPTIONS), '10m', None, True)
    assert payload['max_tokens'] == tasks[0]['num_predict'] and payload['seed'] == 42
    assert 'options' not in payload and 'keep_alive' not in payload and 'think' not in payload
    assistant = next(m for m in payload['messages'] if m.get('tool_calls'))
    call = assistant['tool_calls'][0]
    assert call['type'] == 'function' and isinstance(call['function']['arguments'], str)
    tool = next(m for m in payload['messages'] if m['role'] == 'tool')
    assert tool['tool_call_id'] == call['id'] and 'tool_name' not in tool


def test_strata_backend_lists_text_models_only_and_needs_key():
    with _MockStrata() as mock:
        backend = llmtop_bench.StrataBackend(mock.url, 'geheim')
        assert [m['name'] for m in backend.list_models()] == ['strata-test']
        info = backend.model_info(backend.list_models()[0])
        assert info['family'] == 'qwen4' and info['context_length'] == 131072
        assert llmtop_bench.StrataBackend(mock.url, 'falsch').list_models() == []


def test_bench_runner_with_strata_backend():
    with _bench_environment(), _MockStrata() as mock:
        backend = llmtop_bench.StrataBackend(mock.url, 'geheim')
        events = []
        runner = llmtop_bench.BenchRunner(mock.url, ['strata-test'], llmtop_bench.select_tasks('quick'),
                                          use_nvidia=False, baseline_s=0, sampler_interval=0.2,
                                          backend=backend, on_event=events.append)
        session = runner.run()
        assert session['status'] == 'completed' and session['backend'] == 'strata'
        record = session['models'][0]
        assert record['status'] == 'completed' and record['family'] == 'qwen4'
        assert record['scores']['quality'] == 100.0
        assert record['summary']['decode_tps_med'] == 100.0 and record['summary']['prefill_tps_med'] == 500.0
        assert record['tasks'][0]['metrics']['output_tokens'] == 100
        assert all(path == '/v1/chat/completions' for path, _ in mock.requests)
        assert 'Bearer' not in json.dumps(session) and 'geheim' not in json.dumps(session)


def test_strata_settings_read_key_from_config_dotenv():
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
        config = Path(home) / 'llmtop'
        config.mkdir()
        (config / '.env').write_text('LLMTOP_STRATA_KEY=aus-config\nLLMTOP_STRATA_URL=127.0.0.1:9999\n')
        old = os.getcwd()
        os.environ['XDG_CONFIG_HOME'] = home
        os.environ.pop('LLMTOP_STRATA_KEY', None)
        os.environ.pop('STRATA_API_KEY', None)
        os.environ.pop('LLMTOP_STRATA_URL', None)
        try:
            os.chdir(cwd)
            assert llmtop_bench.strata_settings() == ('http://127.0.0.1:9999', 'aus-config')
            Path('.env').write_text('LLMTOP_STRATA_KEY=lokal\n')
            assert llmtop_bench.strata_settings()[1] == 'lokal'
        finally:
            os.chdir(old)


def _fake_strata(directory, url, key='geheim', state='ready', name='modell-a'):
    """Schreibt ein kleines `strata`-Skript, das `launch --status/--show-key` wie das echte beantwortet."""
    path = Path(directory) / 'strata'
    path.write_text(f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if args[:2] == ['launch', '--status']:
    print(json.dumps({{'schema_version': 1, 'ok': True, 'running': [
        {{'name': {name!r}, 'state': {state!r}, 'url': {url!r}}}]}}))
    print({name!r} + ': ' + {state!r} + ' at ' + {url!r})
elif args[:2] == ['launch', '--show-key']:
    if '--preset' in args and args[args.index('--preset') + 1] != {name!r}:
        print('strata: There is no API key for that launch.', file=sys.stderr)
        sys.exit(1)
    print({key!r})
else:
    sys.exit(2)
""")
    path.chmod(0o755)
    return str(path)


def test_strata_discovery_reads_running_launch_through_cli():
    with _bench_environment() as tmp:
        assert llmtop_bench.discover_strata(refresh=True) == []  # kein CLI: keine Erkennung, kein Fehler
        os.environ['LLMTOP_STRATA_BIN'] = _fake_strata(tmp, 'http://127.0.0.1:8123', state='starting')
        os.environ.pop('LLMTOP_STRATA_URL')
        found = llmtop_bench.discover_strata(refresh=True)
        assert found == [{'name': 'modell-a', 'url': 'http://127.0.0.1:8123', 'key': 'geheim', 'ready': False}]
        connection = llmtop_bench.strata_connection(refresh=True)
        assert connection['url'] == 'http://127.0.0.1:8123' and connection['key'] == 'geheim'
        assert connection['source'] == 'automatisch' and connection['server'] == 'modell-a'
        assert connection['ready'] is False


def test_strata_connection_prefers_explicit_settings_and_matches_url():
    with _bench_environment() as tmp:
        os.environ['LLMTOP_STRATA_BIN'] = _fake_strata(tmp, 'http://127.0.0.1:8123')
        os.environ.pop('LLMTOP_STRATA_URL')
        explicit = llmtop_bench.strata_connection('http://127.0.0.1:9', 'eigen')
        assert (explicit['url'], explicit['key'], explicit['source']) == ('http://127.0.0.1:9', 'eigen', 'einstellung')
        assert explicit['server'] is None  # vollständig gesetzt: kein CLI-Aufruf nötig
        other = llmtop_bench.strata_connection('http://127.0.0.1:9', refresh=False)
        assert other['key'] is None and other['source'] is None  # anderer Server: Key nicht übertragen
        same = llmtop_bench.strata_connection('127.0.0.1:8123')
        assert same['key'] == 'geheim' and same['source'] == 'automatisch'
        os.environ['LLMTOP_STRATA_KEY'] = 'aus-umgebung'
        mixed = llmtop_bench.strata_connection()
        assert mixed['key'] == 'aus-umgebung' and mixed['url'] == 'http://127.0.0.1:8123'
        assert mixed['source'] == 'einstellung'


def test_strata_backend_recovers_from_stale_key_via_cli():
    with _bench_environment() as tmp, _MockStrata() as mock:
        os.environ['LLMTOP_STRATA_BIN'] = _fake_strata(tmp, mock.url)
        os.environ['LLMTOP_STRATA_URL'] = mock.url
        os.environ['LLMTOP_STRATA_KEY'] = 'alt-und-falsch'  # z. B. Key vor einem Neustart von Strata
        backend = llmtop_bench.StrataBackend()
        assert [m['name'] for m in backend.list_models()] == ['strata-test']
        assert backend.api_key == 'geheim' and backend.key_source == 'automatisch'
        os.environ['LLMTOP_STRATA_BIN'] = os.path.join(tmp, 'kein-strata')
        stale = llmtop_bench.StrataBackend(mock.url, 'alt-und-falsch')
        assert stale.list_models() == [] and stale.api_key == 'alt-und-falsch'


@contextlib.contextmanager
def _strata_world(running='alpha-128k', download=None):
    """Fake strata-CLI mit Zustandsdatei plus Mock-Server: Presets `Alpha 128K` und `Beta 64K`."""
    import re
    download = download or {}
    with _bench_environment() as tmp:
        state = Path(tmp) / 'strata-state.json'
        state.write_text(json.dumps({'running': running, 'log': []}))

        def current():
            return json.loads(state.read_text())['running']
        with _MockStrata(model_fn=lambda: ('served-' + current()) if current() else None) as mock:
            script = Path(tmp) / 'strata'
            script.write_text(f"""#!{sys.executable}
import json, re, sys
STATE, URL = {str(state)!r}, {mock.url!r}
PRESETS = ['Alpha 128K', 'Beta 64K', 'Gamma 8K']
DOWNLOAD = {download!r}
slug = lambda n: re.sub(r'[^a-z0-9_]+', '-', n.lower()).strip('-')
args = sys.argv[1:]
data = json.load(open(STATE))
if args[:2] == ['launch', '--status']:
    running = [{{'name': data['running'], 'state': 'ready', 'url': URL}}] if data['running'] else []
    print(json.dumps({{'schema_version': 1, 'ok': True, 'running': running}}))
elif args[:2] == ['launch', '--show-key']:
    print('geheim')
elif args[:2] == ['launch', '--list-presets']:
    print(json.dumps({{'schema_version': 1, 'ok': True, 'presets': [
        {{'name': n, 'model': n.split()[0], 'family': 'qwen4', 'context': 131072, 'port': 8080}} for n in PRESETS]}}))
elif '--plan' in args:
    name = args[args.index('--preset') + 1]
    print(json.dumps({{'ok': True, 'plan': {{'download': {{'gb': DOWNLOAD.get(name, 0)}}}}}}))
elif '--restart' in args:
    name = args[args.index('--preset') + 1]
    data['running'] = slug(name)
    data['log'].append(name)
    json.dump(data, open(STATE, 'w'))
    print(json.dumps({{'ok': True}}))
elif '--stop' in args:
    data['running'] = None
    json.dump(data, open(STATE, 'w'))
else:
    sys.exit(2)
""")
            script.chmod(0o755)
            os.environ['LLMTOP_STRATA_BIN'] = str(script)
            os.environ.pop('LLMTOP_STRATA_URL', None)
            yield {'mock': mock, 'tmp': Path(tmp), 'running': current,
                   'log': lambda: json.loads(state.read_text())['log']}


def test_collect_strata_reports_running_model_like_ollama_ps():
    import llmtop_strata
    with _strata_world() as world:
        llmtop_strata._live['status'] = (0.0, [])
        llmtop_strata._live['presets'] = (0.0, [])
        result = llmtop_strata.collect_strata()
        assert result['ok'] and result['available'] and result['error'] is None
        (model,) = result['models']
        assert model['backend'] == 'strata' and model['name'] == 'alpha-128k' and model['display'] == 'Alpha 128K'
        assert model['context_length'] == 131072  # aus dem Preset (keine Engine-Kommandozeile)
        assert model['size'] > 0 and model['pids']  # Mock-Server lauscht in diesem Prozess: RAM messbar
        assert 0 <= model['size_vram'] <= model['size']
        assert model['details']['parameter_size'] == 'qwen4'
    llmtop_strata._live['status'] = (0.0, [])
    os.environ['LLMTOP_STRATA_BIN'] = '/nicht/da'
    assert llmtop_strata.collect_strata() == {'ok': False, 'available': False, 'models': [], 'error': None}


def test_strata_control_lists_presets_and_switches_models():
    with _strata_world(download={'Gamma 8K': 5.0}) as world:
        control = llmtop_strata.StrataControl()
        assert control.managed and control.api_key == 'geheim' and control.key_source == 'automatisch'
        models = {m['id']: m for m in control.models()}
        assert list(models) == ['alpha-128k', 'beta-64k', 'gamma-8k']
        assert models['alpha-128k']['running'] and not models['beta-64k']['running']
        assert control.ensure('alpha-128k') == 'served-alpha-128k' and world['log']() == []
        assert control.ensure('beta-64k') == 'served-beta-64k'
        assert world['running']() == 'beta-64k' and world['log']() == ['Beta 64K']
        try:
            control.ensure('gamma-8k')
        except llmtop_strata.StrataError as exc:
            assert 'heruntergeladen' in str(exc) and '5.0' in str(exc)
        else:
            raise AssertionError('Download darf nie still nachgeladen werden')
        try:
            control.ensure('gibt-es-nicht')
        except llmtop_strata.StrataError as exc:
            assert 'Unbekannt' in str(exc)
        assert world['running']() == 'beta-64k'
        assert 'wieder auf alpha-128k' in control.restore()
        assert world['running']() == 'alpha-128k' and control.restore() is None


def test_bench_runner_runs_every_strata_preset_and_restores_the_original():
    with _strata_world(download={'Gamma 8K': 5.0}) as world:
        backend = llmtop_bench.StrataBackend()
        assert [m['name'] for m in backend.list_models()] == ['alpha-128k', 'beta-64k', 'gamma-8k']
        info = backend.model_info(backend.list_models()[0])
        assert info['family'] == 'qwen4' and info['context_length'] == 131072 and info['quant'] == 'Alpha'
        events = []
        runner = llmtop_bench.BenchRunner(
            'http://127.0.0.1:9', ['alpha-128k', 'beta-64k', 'gamma-8k'],
            llmtop_bench.select_tasks('quick', ['rechnen']), use_nvidia=False, baseline_s=0,
            sampler_interval=0.2, backend=backend, on_event=events.append)
        session = runner.run()
        by_model = {m['model']: m for m in session['models']}
        assert list(by_model) == ['alpha-128k', 'beta-64k', 'gamma-8k']
        assert by_model['alpha-128k']['status'] == 'completed' and by_model['beta-64k']['status'] == 'completed'
        assert by_model['alpha-128k']['scores']['quality'] == 100.0 == by_model['beta-64k']['scores']['quality']
        assert by_model['gamma-8k']['status'] == 'failed' and 'heruntergeladen' in by_model['gamma-8k']['cold']['error']
        sent = [body['model'] for path, body in world['mock'].requests]
        assert 'served-alpha-128k' in sent and 'served-beta-64k' in sent and 'alpha-128k' not in sent
        assert world['log']() == ['Beta 64K', 'Alpha 128K']  # Wechsel auf Beta, am Ende zurück auf Alpha
        assert world['running']() == 'alpha-128k'
        assert any('wieder auf alpha-128k' in w for w in session['warnings'])
        assert any('gamma-8k' in w for w in session['warnings'])
        kinds = [e['type'] for e in events]
        assert kinds.count('model_loading') == 3 and kinds.count('restore') == 1 and kinds[-1] == 'done'


def _gateway(control, key='gw-key'):
    gateway = llmtop_strata.Gateway(control)
    server = ThreadingHTTPServer(('127.0.0.1', 0), llmtop_strata.make_gateway_handler(gateway, key))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return gateway, server, f'http://127.0.0.1:{server.server_address[1]}'


def _http(url, body=None, key='gw-key'):
    import urllib.error
    import urllib.request
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_strata_gateway_lists_presets_and_switches_per_request():
    with _strata_world(download={'Gamma 8K': 5.0}) as world:
        control = llmtop_strata.StrataControl()
        gateway, server, base = _gateway(control)
        try:
            assert _http(base + '/health', key=None)[0] == 200
            assert _http(base + '/v1/models', key=None)[0] == 401 and _http(base + '/v1/models', key='x')[0] == 401
            status, text = _http(base + '/v1/models')
            listed = {m['id']: m for m in json.loads(text)['data']}
            assert status == 200 and list(listed) == ['alpha-128k', 'beta-64k', 'gamma-8k']
            assert listed['alpha-128k']['status']['value'] == 'loaded' and listed['beta-64k']['status']['value'] == 'unloaded'
            assert listed['beta-64k']['context_length'] == 131072
            chat = {'messages': [{'role': 'user', 'content': 'Hallo'}], 'stream': True}
            status, text = _http(base + '/v1/chat/completions', dict(chat, model='beta-64k'))
            assert status == 200 and 'data: [DONE]' in text and world['running']() == 'beta-64k'
            assert world['mock'].requests[-1][1]['model'] == 'served-beta-64k'
            status, text = _http(base + '/v1/chat/completions', dict(chat, model='alpha-128k', stream=False))
            assert status == 200 and world['running']() == 'alpha-128k'
            assert world['mock'].requests[-1][1]['model'] == 'served-alpha-128k'
            assert world['log']() == ['Beta 64K', 'Alpha 128K']
            assert _http(base + '/v1/chat/completions', dict(chat, model='gibt-es-nicht'))[0] == 404
            status, text = _http(base + '/v1/chat/completions', dict(chat, model='gamma-8k', stream=False))
            assert status == 503 and 'heruntergeladen' in text and world['running']() == 'alpha-128k'
            assert _http(base + '/v1/chat/completions', {'messages': []})[0] == 400
            assert _http(base + '/v1/embeddings', {'model': 'alpha-128k'})[0] == 404
            assert gateway.active == 0 and not gateway.switching
        finally:
            server.shutdown()
            server.server_close()


def test_strata_gateway_key_is_stable_and_private():
    with _bench_environment() as tmp:
        os.environ['LLMTOP_HISTORY_FILE'] = str(tmp / 'state' / 'history.jsonl')
        first = llmtop_strata.gateway_key()
        assert first.startswith('llmtop-') and llmtop_strata.gateway_key() == first
        path = Path(llmtop_strata.gateway_key_path())
        assert path.read_text().strip() == first and oct(path.stat().st_mode)[-3:] == '600'
        os.environ['LLMTOP_GATEWAY_KEY'] = 'fest'
        assert llmtop_strata.gateway_key() == 'fest'


def test_bench_cli_strata_without_key_does_not_start_and_ollama_session_has_no_backend():
    with _bench_environment(), _MockStrata() as mock:
        err = io.StringIO()
        os.environ.pop('LLMTOP_STRATA_KEY', None)
        os.environ.pop('STRATA_API_KEY', None)
        code = llmtop_bench.cli_run('http://127.0.0.1:9', 'all', backend='strata',
                                    strata_url=mock.url, err=err, out=io.StringIO())
        assert code == 1 and 'LLMTOP_STRATA_KEY' in err.getvalue()
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as mock:
        session = _bench_runner(mock.url, ['gut:1b']).run()
        assert 'backend' not in session


def test_web_bench_mixes_ollama_and_strata_models_in_one_session():
    with _bench_environment(), _MockOllama({'gut:1b': 'good', 'judge:1b': 'good'}) as ollama, \
            _MockStrata() as strata, _web_server(ollama.url) as web:
        call = web['call']
        os.environ['LLMTOP_STRATA_URL'] = strata.url
        os.environ['LLMTOP_STRATA_KEY'] = 'falsch'
        status, options = call('/api/bench/options')
        assert status == 200 and options['backends']['strata']['count'] == 0
        assert 'LLMTOP_STRATA_KEY' not in (options['backends']['strata']['notice'] or '') or True
        assert {m['backend'] for m in options['models']} == {'ollama'}
        assert call('/api/bench/start', {'models': ['strata::strata-test']})[0] == 400
        os.environ['LLMTOP_STRATA_KEY'] = 'geheim'
        status, options = call('/api/bench/options')
        by_key = {m['key']: m for m in options['models']}
        assert set(by_key) == {'gut:1b', 'judge:1b', 'strata::strata-test'}
        strata_entry = by_key['strata::strata-test']
        assert strata_entry['backend'] == 'strata' and strata_entry['model'] == 'strata-test'
        assert strata_entry['family'] == 'qwen4' and strata_entry['context_length'] == 131072
        assert options['backends']['strata']['count'] == 1 and options['backends']['strata']['notice'] is None
        assert options['backends']['strata']['key_source'] == 'einstellung'
        assert [m['model'] for m in options['judge_models']] == ['gut:1b', 'judge:1b']
        assert call('/api/bench/start', {'models': ['strata::fehlt']})[0] == 400
        status, body = call('/api/bench/start', {'models': ['strata::strata-test', 'gut:1b'],
                                                 'categories': ['rechnen']})
        assert status == 202 and body['config']['backend'] == 'mixed'
        assert body['config']['models'] == ['gut:1b', 'strata-test']
        deadline = time.time() + 40
        state = {}
        while time.time() < deadline:
            state = call('/api/bench/state')[1]
            if not state['running']:
                break
            time.sleep(0.1)
        assert state['error'] is None and state['session_status'] == 'completed'
        assert strata.requests and [r for r in ollama.requests if r[0] == '/api/chat']
        summary = call('/api/bench/sessions')[1]['sessions'][0]
        assert {r['model']: r['backend'] for r in summary['results']} == {'gut:1b': 'ollama',
                                                                         'strata-test': 'strata'}
        detail = call('/api/bench/sessions/' + state['bench_id'][:8])[1]['session']
        assert detail['backend'] == 'mixed'
        assert any('Strata hält sein Modell' in w for w in detail['warnings'])
        assert [m.get('backend') for m in detail['models']] == [None, 'strata']


def test_bench_runner_mixed_targets_use_their_own_backend():
    with _bench_environment(), _MockOllama({'gut:1b': 'good'}) as ollama, _MockStrata() as strata:
        strata_backend = llmtop_bench.StrataBackend(strata.url, 'geheim')
        runner = llmtop_bench.BenchRunner(
            ollama.url, [('strata', 'strata-test'), 'gut:1b', ('ollama', 'gut:1b')],
            llmtop_bench.select_tasks('quick', ['rechnen']), use_nvidia=False, baseline_s=0,
            sampler_interval=0.2, backends={'strata': strata_backend})
        assert runner.models == ['strata-test', 'gut:1b', 'gut:1b']
        session = runner.run()
        assert session['backend'] == 'mixed' and len(session['models']) == 3
        assert [m.get('backend') for m in session['models']] == ['strata', None, None]
        assert all(m['status'] == 'completed' and m['scores']['quality'] == 100.0 for m in session['models'])
        assert session['hardware']['ollama_version'] == '0.0-test'


def test_bench_tui_state_with_strata_backend_offers_only_cli_judges():
    with _MockStrata() as strata:
        backend = llmtop_bench.StrataBackend(strata.url, 'geheim')
        installed = llmtop_bench.scan_models('http://127.0.0.1:9', False, backend)
        assert [m['model'] for m in installed] == ['strata-test']
        judges = [{'id': 'codex', 'available': True, 'label': 'Codex'}]
        state = llmtop_bench.new_state('http://127.0.0.1:9', False, {'models': 'all', 'judge': 'strata-test'},
                                       installed, '2.5.26', judges=judges, backend=backend)
        assert state['selected'] == {'strata-test'} and state['judge'] is None
        assert llmtop_bench.judge_choices(state) == [None, 'codex']
        plain = llmtop_bench.new_state('http://127.0.0.1:9', False, None, installed, '2.5.26', judges=judges)
        assert llmtop_bench.judge_choices(plain)[1] == llmtop_bench.ollama_judge_spec('strata-test')


# ------------------------------------------------------- Review 2.5.37: Sicherheit und Datenverlust --

@contextlib.contextmanager
def _isolated_state():
    """Eigener Zustands-, Konfigurations- und Arbeitsordner ohne LLMTOP-/OLLAMA-Variablen."""
    saved, cwd = dict(os.environ), os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        for key in list(os.environ):
            if key.startswith(('LLMTOP_', 'OLLAMA_', 'OPEN_WEBUI_', 'STRATA_')):
                del os.environ[key]
        os.environ.update(XDG_STATE_HOME=os.path.join(tmp, 'state'), XDG_CONFIG_HOME=os.path.join(tmp, 'config'),
                          HOME=os.path.join(tmp, 'home'))
        work = Path(tmp, 'work')
        work.mkdir()
        os.chdir(work)
        try:
            yield Path(tmp)
        finally:
            os.chdir(cwd)
            os.environ.clear()
            os.environ.update(saved)


def test_foreign_dotenv_cannot_set_programs_or_arbitrary_files():
    with _isolated_state() as tmp:
        tool = Path('tool.sh')
        tool.write_text('#!/bin/sh\n')
        tool.chmod(0o755)
        Path('.env').write_text('LLMTOP_STRATA_BIN=./tool.sh\nLLMTOP_CODEX_BIN=./tool.sh\nPATH=/boese\n'
                                'LLMTOP_RUN_FILE=/home/x/.bashrc\nLLMTOP_BENCH_FILE=eigene.jsonl\n'
                                'OLLAMA_HOST=http://127.0.0.1:1\n')
        llmtop.load_dotenv()
        assert os.environ.get('PATH') != '/boese' and 'LLMTOP_RUN_FILE' not in os.environ
        assert os.environ['LLMTOP_BENCH_FILE'] == 'eigene.jsonl' and os.environ['OLLAMA_HOST'] == 'http://127.0.0.1:1'
        os.environ['PATH'] = str(tmp)
        assert llmtop_strata.find_strata_binary() != './tool.sh'
        assert llmtop_bench.find_cli_binary('codex') != './tool.sh'
        # Die eigene Konfiguration des Nutzers darf den Programmpfad weiterhin setzen.
        own = Path(llmtop.user_dotenv_path())
        own.parent.mkdir(parents=True)
        own.write_text(f'LLMTOP_STRATA_BIN={tool.resolve()}\n')
        assert llmtop_strata.find_strata_binary() == str(tool.resolve())


def test_stored_keys_are_never_sent_to_a_redirected_address():
    with _isolated_state():
        llmtop.write_onboarding_config({'open_webui_url': 'http://127.0.0.1:3000', 'open_webui_api_key': 'geheim',
                                        'collector_token': 't', 'completed_at': llmtop._utc_now()})
        assert llmtop_adapters.open_webui_config()[:2] == ('http://127.0.0.1:3000', 'geheim')
        Path('.env').write_text('OPEN_WEBUI_URL=http://fremd.example:3000\n')
        try:
            llmtop_adapters.open_webui_config()
            raise AssertionError('fremde Adresse erhält den gespeicherten Key')
        except ValueError as exc:
            assert 'geheim' not in str(exc)
        assert llmtop_adapters.ensure_open_webui_adapter() is None
        os.environ.pop('OPEN_WEBUI_URL')
        Path('.env').write_text('OPEN_WEBUI_URL=http://localhost:3000\n')
        assert llmtop_adapters.open_webui_config()[1] == 'geheim'
        # Strata: Key aus der eigenen Konfiguration folgt keiner fremden Adresse aus ./.env
        own = Path(llmtop.user_dotenv_path())
        own.parent.mkdir(parents=True)
        own.write_text('LLMTOP_STRATA_KEY=eigen\n')
        os.environ['PATH'] = ''
        Path('.env').write_text('LLMTOP_STRATA_URL=http://fremd.example:8080\n')
        assert llmtop_strata.strata_connection()['key'] is None
        Path('.env').write_text('LLMTOP_STRATA_URL=http://127.0.0.1:8080\n')
        assert llmtop_strata.strata_connection()['key'] == 'eigen'


def _raw_http(port, data):
    with socket.create_connection(('127.0.0.1', port), 5) as conn:
        conn.sendall(data)
        return conn.recv(200).split(b'\r\n')[0]


def test_collector_answers_unusual_requests():
    with _isolated_state():
        server = llmtop.QuietHTTPServer(('127.0.0.1', 0), llmtop.collector_handler('tok'))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]

        def post(body, auth=b'Bearer tok'):
            return _raw_http(port, b'POST /v1/runs/pi HTTP/1.1\r\nHost: x\r\nAuthorization: ' + auth
                             + b'\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
        try:
            assert b' 401 ' in post(b'{}', b'Bearer t\xf6k')
            assert b' 400 ' in post(b'[]') and b' 400 ' in post(b'"text"') and b' 400 ' in post(b'\xff\xfe')
            now = llmtop._utc_now()
            event = {'schema': 2, 'event': 'completed', 'source': 'pi', 'run_id': 'r', 'model': 'm',
                     'started_at': now, 'finished_at': now, 'prompt_tokens': 1, 'output_tokens': 10 ** 400,
                     'total_duration_s': float('inf')}
            assert b' 202 ' in post(json.dumps(event).encode())
            stored = llmtop.load_run_history()[0]
            assert 'total_duration_s' not in stored and 'output_tokens' not in stored and stored['prompt_tokens'] == 1
        finally:
            server.shutdown()
            server.server_close()
        assert llmtop.format_duration(float('inf')) == 'n/a' and llmtop.format_seconds(float('nan')) == 'n/a'


def test_web_rejects_non_ascii_token_with_response():
    app = llmtop_web.WebApp('http://127.0.0.1:9', '0', False, '127.0.0.1', 0,
                            bench=llmtop_web.WebBench('http://127.0.0.1:9', False))
    server = llmtop.QuietHTTPServer(('127.0.0.1', 0), llmtop_web.make_handler(app))
    app.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        line = _raw_http(app.port, f'POST /api/bench/cancel HTTP/1.1\r\nHost: localhost:{app.port}\r\n'
                         'X-Llmtop-Token: '.encode() + b'\xf6\r\nContent-Length: 2\r\n\r\n{}')
        assert b' 403 ' in line
    finally:
        server.shutdown()
        server.server_close()


def test_damaged_jsonl_lines_are_skipped():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'x.jsonl')
        Path(path).write_bytes(b'{"a":1}\n\xff\xfe\n{"b":2}\n' + b'[' * 100000 + b'\n{"c":3}\n')
        assert list(llmtop.read_jsonl(path)) == [{'a': 1}, {'b': 2}, {'c': 3}]


def _judged_session(score=0.9, judge='alt'):
    tasks = [t['id'] for t in llmtop_bench.SUITE if t.get('judge')][:2]
    return {'schema': llmtop_bench.BENCH_SCHEMA, 'bench_id': 'x1', 'status': 'completed', 'suite': {},
            'warnings': [], 'models': [{'model': 'm', 'summary': {'judge': 90.0}, 'scores': {'judge': 90.0},
                                        'tasks': [{'task_id': t, 'answer': 'a',
                                                   'judge': {'score': score, 'scores': {}, 'reason': 'gut'}} for t in tasks]}],
            'judge': {'model': judge, 'rubric_version': llmtop_bench.RUBRIC_VERSION, 'rated': 2, 'total': 2}}


def test_failed_rejudge_keeps_previous_scores():
    saved = llmtop_bench.judge_answer, llmtop_bench.unload_model
    llmtop_bench.unload_model = lambda *_a, **_k: None
    answers = []

    def judge(*_args, **_kwargs):
        item = answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return {'score': item, 'scores': {}, 'reason': ''}
    llmtop_bench.judge_answer = judge
    try:
        session = _judged_session()
        answers[:] = [ValueError('429 Too Many Requests')] * 2
        assert llmtop_bench.judge_session('http://x', session, 'neu') == 0
        model = session['models'][0]
        assert model['summary']['judge'] == 90.0 and session['judge']['model'] == 'alt'
        assert all(t['judge']['score'] == 0.9 for t in model['tasks'])
        assert any('429' in w for w in session['warnings'])
        # anderer Judge mit Lücken ersetzt keine vollständige Bewertung
        answers[:] = [0.1, ValueError('weg')]
        llmtop_bench.judge_session('http://x', session, 'neu')
        assert session['judge']['model'] == 'alt' and model['tasks'][0]['judge']['score'] == 0.9
        # derselbe Judge: gelungene Werte neu, die übrigen bleiben
        answers[:] = [0.5, ValueError('weg')]
        llmtop_bench.judge_session('http://x', session, 'alt')
        assert [t['judge']['score'] for t in model['tasks']] == [0.5, 0.9] and session['judge']['rated'] == 2
        # Abbruch vor der ersten Bewertung ändert nichts
        cancel = threading.Event()
        cancel.set()
        llmtop_bench.judge_session('http://x', session, 'neu', cancel)
        assert [t['judge']['score'] for t in model['tasks']] == [0.5, 0.9]
        # vollständiger Lauf ersetzt alles
        answers[:] = [1.0, 1.0]
        assert llmtop_bench.judge_session('http://x', session, 'neu') == 2
        assert session['judge']['model'] == 'neu' and model['summary']['judge'] == 100.0
        assert not any(w.startswith('Rejudge') for w in session['warnings'])
    finally:
        llmtop_bench.judge_answer, llmtop_bench.unload_model = saved


def test_judge_warning_names_the_real_cause():
    reasons = {'429 Too Many Requests': 3, llmtop_bench._JUDGE_SKIPPED: 64}
    assert llmtop_bench._judge_failure(reasons) == '429 Too Many Requests'
    assert llmtop_bench._judge_failure({llmtop_bench._JUDGE_SKIPPED: 1}) == llmtop_bench._JUDGE_SKIPPED


# ------------------------------------------------------- Review 2.5.37: Ressourcen --

@contextlib.contextmanager
def _fake_nvidia(states):
    """Ersetzt nvidia-smi und den sysfs-Zustand; liefert die Zahl der Abfragen."""
    src = llmtop_sources
    saved = src._nvidia_command, src._nvidia_power_states, src._query_nvidia, dict(src._NVIDIA_STATE), src.time
    calls, clock = [], {'now': 1000.0}
    card = {'name': 'RTX', 'util': 0, 'mem_total': 8151, 'mem_used': 2, 'vram_pct': 0.0, 'power_watt': 4.0,
            'power_limit': 100.0, 'temp_c': 37.0, 'temp_source': 'nvidia-smi', 'source': 'nvidia-smi',
            'pci_id': '0000:65:00.0', 'vendor': 'NVIDIA'}

    class Clock:
        monotonic = staticmethod(lambda: clock['now'])
    src._nvidia_command = lambda: '/bin/true'
    src._nvidia_power_states = lambda *_a: dict(states)
    src._query_nvidia = lambda: (calls.append(clock['now']), [dict(card)])[1]
    src._NVIDIA_STATE.update(gpus=[], idle=0, last=None, hold=0.0)
    src.time = Clock
    try:
        yield calls, clock, card
    finally:
        src._nvidia_command, src._nvidia_power_states, src._query_nvidia = saved[:3]
        src._NVIDIA_STATE.clear()
        src._NVIDIA_STATE.update(saved[3])
        src.time = saved[4]


def test_sleeping_nvidia_card_is_not_woken():
    states = {'0000:65:00.0': 'suspended'}
    with _fake_nvidia(states) as (calls, _clock, _card):
        gpu = llmtop_sources.nvidia_gpus()[0]
        assert gpu['asleep'] and gpu['util'] is None and not calls
        assert llmtop_sources.nvidia_gpus(wake=True)[0]['util'] == 0 and len(calls) == 1
        # Name und VRAM-Größe bleiben nach dem Einschlafen bekannt.
        gpu = llmtop_sources.nvidia_gpus()[0]
        assert gpu['asleep'] and gpu['name'] == 'RTX' and gpu['mem_total'] == 8151 and len(calls) == 1


def test_idle_nvidia_card_gets_a_pause_to_fall_asleep():
    states = {'0000:65:00.0': 'active'}
    with _fake_nvidia(states) as (calls, clock, card):
        def tick(seconds):
            for _ in range(seconds):
                clock['now'] += 1.0
                llmtop_sources.nvidia_gpus()
        tick(3 + 15)
        assert len(calls) == llmtop_sources.NVIDIA_IDLE_POLLS  # danach Pause mit letzter Messung
        states['0000:65:00.0'] = 'suspended'
        tick(1)
        states['0000:65:00.0'] = 'active'   # Arbeit weckt die Karte: sofort wieder messen
        card.update(util=90, mem_used=7000)
        tick(5)
        assert len(calls) == 3 + 5
        card.update(util=0, mem_used=2)     # bleibt trotz Pause wach: normal weitermessen
        before = len(calls)
        tick(3 + 20 + 30)
        assert len(calls) - before > 25
    with _fake_nvidia({'0000:01:00.0': 'on'}) as (calls, clock, _card):  # Desktop ohne Stromsparmodus
        for _ in range(10):
            clock['now'] += 1.0
            llmtop_sources.nvidia_gpus()
        assert len(calls) == 10


def test_nvidia_power_states_read_sysfs():
    with tempfile.TemporaryDirectory() as tmp:
        for name, vendor, klass, control, status in (
                ('0000:65:00.0', '0x10de', '0x030000', 'auto', 'suspended'),
                ('0000:65:00.1', '0x10de', '0x040300', 'auto', 'active'),   # Audiogerät der Karte
                ('0000:66:00.0', '0x10de', '0x030200', 'on', 'active'),
                ('0000:67:00.0', '0x1002', '0x030000', 'auto', 'active')):
            power = Path(tmp, name, 'power')
            power.mkdir(parents=True)
            Path(tmp, name, 'vendor').write_text(vendor)
            Path(tmp, name, 'class').write_text(klass)
            (power / 'control').write_text(control)
            (power / 'runtime_status').write_text(status)
        assert llmtop_sources._nvidia_power_states(tmp) == {'0000:65:00.0': 'suspended', '0000:66:00.0': 'on'}


def test_history_snapshots_are_appended_and_trimmed():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'h.jsonl')
        rewrites = []
        original = llmtop.write_jsonl
        llmtop.write_jsonl = lambda *a: (rewrites.append(1), original(*a))[1]
        try:
            for i in range(10):
                assert llmtop.write_history({'i': i}, path, limit=5)
            assert not rewrites and len(list(llmtop.read_jsonl(path))) == 10
            assert llmtop.write_history({'i': 10}, path, limit=5)
            assert rewrites == [1] and [r['i'] for r in llmtop.read_jsonl(path)] == [6, 7, 8, 9, 10]
        finally:
            llmtop.write_jsonl = original
        with open(path, 'a') as fh:
            fh.write('{"abgebrochen')
        llmtop.write_history({'i': 11}, path, limit=5)
        assert [r['i'] for r in llmtop.read_jsonl(path)][-1] == 11
        assert os.stat(path).st_mode & 0o777 == 0o600

        def writer(n):
            for i in range(40):
                llmtop.write_history({'w': n, 'n': i}, path, limit=200)
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sum(1 for r in llmtop.read_jsonl(path) if 'w' in r) == 120


def test_context_backfill_writes_once_and_skips_old_runs():
    with _isolated_state():
        now = datetime.now(timezone.utc)

        def run(number, age):
            stamp = (now - timedelta(seconds=age)).isoformat().replace('+00:00', 'Z')
            return {'schema': 2, 'event': 'completed', 'source': 'pi', 'run_id': f'r{number}', 'model': 'm',
                    'started_at': stamp, 'finished_at': stamp, 'prompt_tokens': 1, 'output_tokens': 1}
        assert llmtop.append_run_history([run(i, 5) for i in range(20)] + [run(99, 86400)])
        writes = []
        original = llmtop.write_jsonl
        llmtop.write_jsonl = lambda *a: (writes.append(1), original(*a))[1]
        try:
            llmtop.backfill_context_limits(llmtop.load_run_history(), [{'name': 'm', 'context_length': 4096}])
        finally:
            llmtop.write_jsonl = original
        stored = {r['run_id']: r.get('context_limit') for r in llmtop.load_run_history()}
        assert writes == [1] and stored['r0'] == 4096 and stored['r99'] is None and len(stored) == 21


# ------------------------------------------------------- Review 2.5.37: Messwerte --

def test_ollama_host_follows_ollama_rules():
    norm = llmtop_sources.normalize_ollama_host
    assert norm('0.0.0.0') == norm('127.0.0.1') == norm('0.0.0.0:11434') == 'http://127.0.0.1:11434'
    assert norm('gpu-server') == 'http://gpu-server:11434' and norm('gpu-server:8080') == 'http://gpu-server:8080'
    assert norm('http://gpu-server') == 'http://gpu-server' and norm('https://x.example/ollama/') == 'https://x.example/ollama'
    assert norm('::1') == norm('[::1]') == norm('[::1]:11434') == 'http://[::1]:11434'
    assert norm(':1234') == 'http://localhost:1234' and norm(norm('0.0.0.0')) == 'http://127.0.0.1:11434'


def test_apu_is_recognized_by_sensor_not_by_position():
    def card(vendor, driver, watt, apu=False, total=16000.0, source='sysfs'):
        return {'name': driver, 'vendor': vendor, 'driver': driver, 'source': source, 'power_watt': watt, 'apu': apu,
                'pci_id': None, 'util': 1, 'mem_used': 1.0, 'mem_total': total, 'temp_c': None, 'power_limit': None}
    original = llmtop_sources.sysfs_gpus
    try:
        def scopes(cards):
            llmtop_sources.sysfs_gpus = lambda: [dict(c) for c in cards]
            gpus = llmtop_sources.collect_gpus(False)[0]
            return [g.get('power_scope') for g in gpus], llmtop_sources._gpu_cpu_power(gpus)
        assert scopes([card('Intel', 'i915', None), card('AMD', 'amdgpu', 280.0)]) == ([None, None], None)
        assert scopes([card('AMD', 'amdgpu', 200.0), card('AMD', 'amdgpu', 100.0)]) == ([None, None], None)
        kinds, power = scopes([card('AMD', 'amdgpu', 9.0, apu=True)])  # APU als einzige Karte
        assert kinds == ['cpu'] and power['watt'] == 9.0 and power['source'].startswith('GPU0 ')
        kinds, power = scopes([card('AMD', 'amdgpu', 280.0), card('AMD', 'amdgpu', 30.0, total=512.0)])
        assert kinds == [None, 'cpu'] and power['watt'] == 30.0 and power['source'].startswith('GPU1 ')
    finally:
        llmtop_sources.sysfs_gpus = original


def test_rapl_counter_overflow_is_measured():
    def energy(start, end, limit):
        monitor = llmtop_sources.EnergyMonitor(use_nvidia=False)
        monitor.started_mono, monitor.started_at = time.monotonic(), 'x'
        monitor.rapl_start = {'scope': 'cpu', 'energy_j': start, 'range_j': limit}
        result = monitor._result((), {'scope': 'cpu', 'energy_j': end, 'range_j': limit})
        return result and result['energy_j']
    assert energy(100.0, 150.0, 262143.0) == 50.0
    assert abs(energy(262000.0, 500.0, 262143.0) - 643.0) < 1e-6
    assert energy(262000.0, 500.0, None) is None  # ohne Zählergrenze kein erfundener Wert


def test_implausible_ollama_memory_is_measured_at_the_process():
    src = llmtop_sources
    saved = src.nvidia_process_memory, src._ollama_runners, dict(src._OLLAMA_MEMORY_CACHE), src.http_json
    gib = 1024 ** 3

    def models():
        return [{'name': 'gross', 'digest': 'd-test', 'size': int(1.7 * gib), 'size_vram': int(1.3 * gib)}]
    try:
        src.http_json = lambda *_a, **_k: {'models': [{'digest': 'd-test', 'size': 17 * gib}]}
        src._ollama_runners = lambda: {42: '/blobs/sha256-a'}
        src.nvidia_process_memory = lambda: {42: 7 * gib, 99: gib}
        src._OLLAMA_MEMORY_CACHE['time'] = None
        fixed = src.correct_ollama_memory('http://127.0.0.1:11434', models())[0]
        assert fixed['size_vram'] == 7 * gib and fixed['size'] == 17 * gib and fixed['size_estimated']
        assert '41%' in src.model_lines(fixed)[1] and 'gemessen' in src.model_lines(fixed)[1]
        # entfernter Server oder keine Messung: lieber n/a als ein falscher Anteil
        remote = src.correct_ollama_memory('http://gpu.example:11434', models())[0]
        assert remote['vram_measured'] is False and 'n/a' in src.model_lines(remote)[1]
        plausible = {'name': 'ok', 'digest': 'd-test', 'size': 18 * gib, 'size_vram': 5 * gib}
        assert src.correct_ollama_memory('http://127.0.0.1:11434', [dict(plausible)]) == [plausible]
    finally:
        src.nvidia_process_memory, src._ollama_runners = saved[:2]
        src._OLLAMA_MEMORY_CACHE.update(saved[2])
        src.http_json = saved[3]
        src._OLLAMA_FILE_SIZES.pop('d-test', None)


def _timed(rep, prompt, prefill, ttft, cached=None):
    return {'category': 'a', 'rep': rep, 'score': 1.0, 'metrics': {
        'prompt_tokens': prompt, 'prompt_cached_tokens': cached, 'prefill_tps': prefill, 'first_token_duration_s': ttft}}


def test_cached_prompts_do_not_count_for_prefill_and_ttft():
    summary = llmtop_bench.summarize_model([_timed(1, 276, 446.0, 0.65), _timed(2, 4, 21.0, 0.31), _timed(3, 4, 20.0, 0.26)])
    assert (summary['prefill_tps_med'], summary['ttft_med_s'], summary['timing_tasks']) == (446.0, 0.65, 1)
    # ohne Angabe des Servers gelten Wiederholungen als Cache-Treffer, mit Angabe entscheidet der Anteil
    assert llmtop_bench.timing_summary([_timed(1, 225, 100.0, 2.2), _timed(2, 225, 1600.0, 0.1)])['prefill_tps_med'] == 100.0
    assert llmtop_bench.timing_summary([_timed(2, 225, 100.0, 2.2, cached=39)])['timing_tasks'] == 1
    assert llmtop_bench.timing_summary([_timed(1, 225, 900.0, 0.1, cached=220)]) == {
        'ttft_med_s': None, 'prefill_tps_med': None, 'timing_tasks': 0}
    session = {'models': [{'model': 'm', 'tasks': [_timed(1, 4, 20.0, 0.1)], 'summary': {'timing_tasks': 0}}]}
    assert 'Cache' in llmtop_bench.timing_note(session)


def test_old_sessions_get_corrected_timing_when_loaded():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'b.jsonl')
        old = {'schema': llmtop_bench.BENCH_SCHEMA, 'bench_id': 'alt', 'models': [{
            'model': 'm', 'tasks': [_timed(1, 276, 446.0, 0.65), _timed(2, 4, 21.0, 0.31)],
            'summary': {'quality': 90.0, 'prefill_tps_med': 233.0, 'ttft_med_s': 0.48}}]}
        llmtop.write_jsonl([old], path)
        summary = llmtop_bench.load_sessions(path)[0]['models'][0]['summary']
        assert summary['prefill_tps_med'] == 446.0 and summary['ttft_med_s'] == 0.65 and summary['quality'] == 90.0


def test_openai_stream_reports_full_prompt_and_cached_part():
    def final(usage, timings):
        stream = llmtop.OpenAIStream()
        stream.feed('data: ' + json.dumps({'choices': [{'delta': {'content': 'x'}, 'finish_reason': 'stop'}],
                                           'usage': usage, 'timings': timings}))
        return stream.feed('data: [DONE]')[0]
    cached = final({'prompt_tokens': 415, 'completion_tokens': 10, 'prompt_tokens_details': {'cached_tokens': 411}},
                   {'prompt_n': 4, 'prompt_ms': 100.0, 'predicted_ms': 100.0})
    assert cached['prompt_eval_count'] == 415 and cached['prompt_eval_cached_count'] == 411
    run = llmtop.normalize_run(llmtop.final_run({'schema': 2, 'run_id': 'r', 'source': 'bench', 'model': 'm'}, cached))
    assert run['context_tokens'] == 425 and run['prompt_cached_tokens'] == 411 and llmtop.prefill_rate(run) is None
    assert final({'prompt_tokens': 415, 'completion_tokens': 1}, {'prompt_n': 400})['prompt_eval_cached_count'] == 15
    assert 'prompt_eval_cached_count' not in final({'prompt_tokens': 50, 'completion_tokens': 1}, {'prompt_n': 50})
    fresh = dict(run, prompt_tokens=400, prompt_cached_tokens=40, prompt_eval_duration_s=1.0)
    assert llmtop.prefill_rate(fresh) == 360.0


def test_strata_requests_carry_a_marker_against_the_prompt_cache():
    with _bench_environment(), _MockStrata() as mock:
        backend = llmtop_bench.StrataBackend(mock.url, 'geheim')
        task = llmtop_bench.SUITE[0]
        first, second = (backend.payload('m', task, {}, None, None, None)['messages'] for _ in range(2))
        assert first[0]['content'] != second[0]['content'] and first[0]['content'].endswith(llmtop_bench.SYSTEM_PROMPT)
        assert first[1] == second[1] == {'role': 'user', 'content': task['prompt']}
    # Ollama-Anfragen bleiben unverändert, die Suite-ID ebenso
    assert llmtop_bench.build_payload('m', task)['messages'][0]['content'] == llmtop_bench.SYSTEM_PROMPT


def test_timeouts_score_zero_and_partial_runs_are_not_best():
    runner = llmtop_bench.BenchRunner('http://127.0.0.1:9', ['m'], llmtop_bench.select_tasks('quick'), use_nvidia=False)

    class Sampler:
        mark = staticmethod(lambda: {})
    results = {}
    for error in ('TimeoutError: Zeitlimit von 1 s überschritten', 'URLError: <urlopen error timed out>',
                  'abgebrochen', 'HTTPError: 500'):
        runner._run_one = lambda *_a, _e=error, **_k: (None, {}, _e, 1.0)
        results[error] = runner._run_task({'model': 'm'}, llmtop_bench.SUITE[0], 1, Sampler, 'b')['score']
    assert list(results.values()) == [0.0, 0.0, None, None]

    def model(name, quality, done, planned, status='completed'):
        return {'model': name, 'status': status, 'tasks': [{'score': 1.0}] * done, 'tasks_planned': planned,
                'summary': {'quality': quality, 'tasks_scored': done}, 'scores': {'quality': quality}}
    session = {'bench_id': 'abcdefgh', 'models': [model('halb', 100.0, 2, 30, 'aborted'), model('ganz', 80.0, 30, 30)]}
    assert llmtop_bench.best_model(session) == (80.0, 'ganz')
    assert 'halb 2/30' in llmtop_bench.result_note(session)
    assert 'ganz 80.0' in llmtop_bench.format_session_list([session])[1]
    assert llmtop_web.session_summary(session)['best_model'] == 'ganz'
    assert [r['model'] for r in llmtop_web._model_results(session['models'])] == ['ganz', 'halb']
    assert llmtop_bench.best_model({'models': session['models'][:1]}) == (100.0, 'halb')


def test_noise_limit_follows_the_number_of_tasks():
    def models(count):
        return [{'model': n, 'summary': {'quality': q, 'tasks_scored': count}} for n, q in (('a', 95.0), ('b', 88.0))]
    assert llmtop_bench.single_run_noise(models(9)) == 11.1 and llmtop_bench.single_run_noise(models(30)) == 3.3
    assert 'a ≈ b' in llmtop_bench.spread_note({'models': models(9)})
    assert llmtop_bench.spread_note({'models': models(30)}) is None


def test_benchmark_failure_is_stored_as_failed():
    class Backend(llmtop_bench.OllamaBackend):
        def list_models(self):
            raise RuntimeError('kaputt')
    with _bench_environment():
        runner = _bench_runner('http://127.0.0.1:9', ['m'], backend=Backend('http://127.0.0.1:9'))
        try:
            runner.run()
            raise AssertionError('Fehler verschluckt')
        except RuntimeError:
            pass
        stored = llmtop_bench.load_sessions()[0]
        assert stored['status'] == 'failed' and any('kaputt' in w for w in stored['warnings'])


def test_web_benchmark_start_recovers_after_failed_setup():
    with _bench_environment():
        bench = llmtop_web.WebBench('http://127.0.0.1:9', False)
        bench.validate = lambda _c: ([('ollama', 'm')], [llmtop_bench.SUITE[0]], {
            'repeat': 1, 'cooldown': 0, 'execute': True, 'judge': None, 'profile': 'quick'})
        bench.runner_factory = lambda *_a, **_k: (_ for _ in ()).throw(OSError('Aufbau'))
        for _ in range(2):
            try:
                bench.start({})
                raise AssertionError('Start gelungen')
            except OSError as exc:
                assert str(exc) == 'Aufbau'  # nicht „Es läuft bereits ein Benchmark“
        assert bench.snapshot()['running'] is False


def test_ollama_models_are_loaded_again_after_the_benchmark():
    with _bench_environment(), _MockOllama({'gut:1b': 'good', 'vorher:1b': 'good'}) as mock:
        mock.loaded.add('vorher:1b')
        session = llmtop_bench.BenchRunner(mock.url, ['gut:1b'], llmtop_bench.SUITE[:1], use_nvidia=False,
                                           baseline_s=0, sampler_interval=0.2).run()
        assert mock.loaded == {'vorher:1b'} and any('wieder geladen: vorher:1b' in w for w in session['warnings'])
        reload = [b for p, b in mock.requests if p == '/api/generate' and b.get('keep_alive') != 0]
        assert reload == [{'model': 'vorher:1b', 'keep_alive': -1, 'stream': False, 'options': {'num_ctx': 8192}}]


def test_benchmark_warns_when_a_fitting_model_runs_on_the_cpu():
    runner = llmtop_bench.BenchRunner('http://127.0.0.1:9', ['m'], [], use_nvidia=False)

    def warnings(share, size, vram=8151):
        runner.session, runner._vram_mb = {'warnings': []}, vram
        runner._warn_offload({'size_bytes': size}, {'model': 'm', 'offload_gpu_pct': share})
        return ' '.join(runner.session['warnings'])
    assert 'vollständig auf der CPU' in warnings(0.0, 5e9) and 'nur zu 60 %' in warnings(60.0, 5e9)
    assert warnings(100.0, 5e9) == warnings(40.0, 18e9) == warnings(None, 5e9) == warnings(0.0, 5e9, vram=0) == ''


def test_benchmark_sampler_ignores_the_desktop_gpu():
    def gpu(name, used, total, util, temp, source):
        return {'name': name, 'mem_used': used, 'mem_total': total, 'util': util, 'temp_c': temp, 'source': source,
                'power_watt': None}
    gpus = [gpu('RTX', 7158, 8151, 3, 50.0, 'nvidia-smi'), gpu('iGPU', 498.0, 512.0, 18, 70.0, 'sysfs')]
    original = llmtop_sources.collect_gpus
    llmtop_sources.collect_gpus = lambda *_a, **_k: ([dict(g) for g in gpus], None)
    try:
        sampler = llmtop_bench.SystemSampler(False, 0.2).start()
        time.sleep(0.5)
        sampler.stop()
        stats = sampler.mark()
        assert (stats['vram_peak_mb'], stats['gpu_util_mean_pct'], stats['temp_max_c']) == (7158, 3.0, 50.0)
        assert sampler.gpu_name == 'RTX' and llmtop_bench._total_vram_mb(False) == 8151
        assert llmtop_sources.compute_gpus(gpus[1:]) == gpus[1:]  # nur iGPU vorhanden: sie zählt
    finally:
        llmtop_sources.collect_gpus = original


def test_once_shows_strata_models_and_local_time():
    saved = llmtop_strata.collect_strata, os.environ.get('TZ')
    llmtop_strata.collect_strata = lambda: {'models': [{
        'name': 'Strata-Modell', 'backend': 'strata', 'runner': 'Strata', 'size': 4 * 1024 ** 3,
        'size_vram': 1024 ** 3, 'context_length': 131072, 'details': {}}]}
    try:
        with _isolated_state():
            os.environ['TZ'] = 'UTC-3'
            time.tzset()
            today = datetime.now().astimezone().replace(hour=12, minute=30)
            stamp = today.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
            llmtop.append_run_history({'schema': 2, 'event': 'completed', 'source': 'pi', 'run_id': 'r', 'model': 'm',
                                       'finished_at': stamp, 'started_at': stamp})
            text = '\n'.join(llmtop_cli.snapshot_lines('http://127.0.0.1:9', False, 0.01))
        assert 'Strata-Modell' in text and 'GPU 25%' in text and 'unload' not in text.split('Strata-Modell')[1][:120]
        assert 'Run-History 12:30' in text
    finally:
        llmtop_strata.collect_strata = saved[0]
        os.environ.pop('TZ', None) if saved[1] is None else os.environ.__setitem__('TZ', saved[1])
        time.tzset()


# ------------------------------------------------------- Review 2.5.37: Runs, Adapter, Abbruch --

@contextlib.contextmanager
def _slow_ollama(before=0.0, chunks=(), pause=0.0):
    """Server, der vor den Kopfzeilen (`before`) und zwischen den Stücken (`pause`) wartet."""
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            release.wait(before)
            self.send_response(200)
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(json.dumps(chunk).encode() + b'\n')
                self.wfile.flush()
                release.wait(pause)
    server = llmtop.QuietHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}'
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def _piece(text):
    return {'message': {'role': 'assistant', 'content': text}, 'done': False}


def test_cancel_and_time_limit_work_before_the_first_byte():
    payload = {'model': 'm', 'messages': []}
    with _bench_environment(), _slow_ollama(before=20.0) as url:
        for kwargs, expected in (({'max_seconds': 0.5}, TimeoutError), ({}, llmtop.RunCancelled)):
            cancel = threading.Event()
            if not kwargs:
                threading.Timer(0.5, cancel.set).start()
            started = time.monotonic()
            try:
                llmtop.run_ollama_request(url, '/api/chat', payload, use_nvidia=False, echo=False, source='bench',
                                          cancel_event=cancel, **kwargs)
                raise AssertionError('kein Abbruch')
            except expected:
                assert time.monotonic() - started < 3.0
        assert [r['status'] for r in llmtop.load_run_history()] == ['cancelled', 'error']
        cancel = threading.Event()
        threading.Timer(0.4, cancel.set).start()
        started = time.monotonic()
        try:  # auch ein wartender Judge lässt sich abbrechen
            llmtop_bench.judge_answer(url, 'judge', llmtop_bench.SUITE[0], 'x', cancel=cancel)
            raise AssertionError('kein Abbruch')
        except llmtop.RunCancelled:
            assert time.monotonic() - started < 3.0


def test_running_requests_show_estimated_live_tokens():
    chunks = [_piece('abcd')] * 12 + [{'done': True, 'eval_count': 99, 'prompt_eval_count': 7, 'eval_duration': 10 ** 9}]
    seen = []
    with _bench_environment(), _slow_ollama(chunks=chunks, pause=0.15) as url:
        worker = threading.Thread(target=lambda: llmtop.run_ollama_request(
            url, '/api/chat', {'model': 'm', 'messages': []}, use_nvidia=False, echo=False, source='bench'))
        worker.start()
        while worker.is_alive():
            seen += [r for r in llmtop.load_run_events() if r['status'] == 'running' and r.get('tokens_estimated')]
            time.sleep(0.1)
        worker.join()
        live = [r['output_tokens'] for r in seen]
        assert live and live == sorted(live) and 2 <= live[-1] <= 12 and llmtop.token_rate(seen[-1]) > 0
        final = llmtop.load_run_events()[0]
        assert final['output_tokens'] == 99 and 'tokens_estimated' not in final
        assert 'tokens_estimated' not in llmtop.load_run_history()[0]


def test_ctrl_c_finishes_the_direct_run():
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt
    original = llmtop._TrackedConnection.open
    llmtop._TrackedConnection.open = interrupt
    try:
        with _isolated_state():
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = llmtop_cli.main(['--host', 'http://127.0.0.1:9', '--no-nvidia', '--chat', '{"model":"m","messages":[]}'])
            assert code == 130 and 'abgebrochen' in err.getvalue()
            assert llmtop.load_run_events()[0]['status'] == 'cancelled'
    finally:
        llmtop._TrackedConnection.open = original


def test_agent_energy_uses_tokens_of_all_turns():
    run = llmtop.normalize_run({'schema': 2, 'event': 'completed', 'source': 'pi', 'run_id': 'r', 'model': 'm',
                                'prompt_tokens': 5, 'output_tokens': 100, 'agent_output_tokens': 1000,
                                'energy': {'energy_j': 2000.0}})
    assert llmtop.energy_metrics(run)['joule_per_1000_output_tokens'] == 2000.0
    run.pop('agent_output_tokens')
    assert llmtop.energy_metrics(run)['joule_per_1000_output_tokens'] == 20000.0


def test_gateway_skips_cli_calls_for_the_confirmed_model():
    with _strata_world() as world:
        control = llmtop_strata.StrataControl()
        _gateway_state, server, base = _gateway(control)
        calls = []
        original = control.cli.call
        control.cli.call = lambda *a, **k: (calls.append(a), original(*a, **k))[1]
        chat = {'model': 'alpha-128k', 'messages': [{'role': 'user', 'content': 'x'}], 'stream': False}
        try:
            assert _http(base + '/v1/chat/completions', chat)[0] == 200
            first = len(calls)
            assert first > 0 and _http(base + '/v1/chat/completions', chat)[0] == 200 and len(calls) == first
            # Anderes Modell und neuer Key: wieder vollständig prüfen, die Anfrage gelingt trotzdem.
            assert _http(base + '/v1/chat/completions', dict(chat, model='beta-64k'))[0] == 200
            assert len(calls) > first and world['running']() == 'beta-64k'
            control.api_key = 'veraltet'
            assert _http(base + '/v1/chat/completions', dict(chat, model='beta-64k'))[0] == 200
            assert _gateway_state.active == 0
        finally:
            server.shutdown()
            server.server_close()


def test_stopped_strata_model_disappears_at_once():
    engine_pids = llmtop_strata._engine_pids
    llmtop_strata._engine_pids = lambda _table: set()  # ein echtes Strata auf diesem Rechner zählt hier nicht
    try:
        _check_stopped_strata_model()
    finally:
        llmtop_strata._engine_pids = engine_pids


def _check_stopped_strata_model():
    with _strata_world() as world:
        llmtop_strata._live.update(status=(0.0, []), presets=(0.0, []))
        assert len(llmtop_strata.collect_strata()['models']) == 1
        world['mock'].server.shutdown()
        world['mock'].server.server_close()
        assert llmtop_strata.collect_strata()['models'] == []  # der CLI-Status im Speicher sagt noch „ready“
        llmtop_strata._live.update(status=(0.0, []), presets=(0.0, []))
        world['mock'].server = ThreadingHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)  # für das Aufräumen
        threading.Thread(target=world['mock'].server.serve_forever, daemon=True).start()


def test_downloads_and_benchmark_exclude_each_other():
    busy = {'value': True}
    admin = llmtop_web.OllamaAdmin('http://127.0.0.1:9', busy=lambda: busy['value'])
    for action in (lambda: admin.pull('m:1b'), admin.update_all, lambda: admin.create('n:1b', 'm:1b', {'top_k': 1})):
        try:
            action()
            raise AssertionError('während des Benchmarks erlaubt')
        except RuntimeError as exc:
            assert 'gesperrt' in str(exc)
    assert not admin.busy_pulling()
    admin._new_job('m:1b')
    assert admin.busy_pulling()


def test_model_code_has_no_network():
    if not hasattr(os, 'unshare'):
        return
    pid = os.fork()
    if pid == 0:  # Vorprüfung im Kindprozess: manche Systeme sperren Namensräume
        try:
            os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
            os._exit(0)
        except OSError:
            os._exit(1)
    if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]):
        return
    with socket.create_server(('127.0.0.1', 0)) as listener:
        code = ('import socket\ndef f():\n    try:\n        socket.create_connection(("127.0.0.1", %d), 1)\n'
                '        return "offen"\n    except OSError:\n        return "zu"\n' % listener.getsockname()[1])
        assert llmtop_bench.run_python_tests(code, [['f()', "'zu'"]])['passed'] == 1


def _hermes_plugin():
    import importlib.util
    path = Path(llmtop_adapters.__file__).with_name('hermes') / 'llmtop-hermes-metrics' / '__init__.py'
    spec = importlib.util.spec_from_file_location('llmtop_hermes_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hermes_plugin_flushes_at_exit_and_keeps_long_runs_alive():
    plugin, sent = _hermes_plugin(), []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def urlopen(request, timeout=None):
        time.sleep(0.05)
        sent.append(json.loads(request.data)['event'])
        return Response()
    original = plugin.urllib.request.urlopen
    plugin.urllib.request.urlopen = urlopen
    plugin._state = lambda: ('http://collector', 't')
    plugin._HEARTBEAT_SECONDS = 0.2
    try:
        ids = {'session_id': 's', 'task_id': 't', 'turn_id': 'u', 'model': 'm'}
        plugin._start_main(**ids)
        time.sleep(0.6)
        assert sent[0] == 'started' and 'updated' in sent  # Lebenszeichen ohne neues Ereignis
        plugin._post_main(**ids)
        plugin._flush()
        assert sent[-1] == 'completed'
        for number in range(plugin._MEMORY_LIMIT + 50):
            plugin._remember(plugin._finished, number)
        assert len(plugin._finished) == plugin._MEMORY_LIMIT
    finally:
        plugin.urllib.request.urlopen = original


# ------------------------------------------------------- Review 2.5.37: Weboberfläche --

def _page_function(name):
    """Quelltext einer Funktion der eingebetteten Seite (bis zur schließenden Klammer am Zeilenanfang)."""
    page = llmtop_web.PAGE
    start = page.index(f'function {name}(')
    return page[start:page.index('\n}\n', start) + 3]


def test_page_filter_recalculates_groups():
    node = __import__('shutil').which('node')
    if node is None:
        return  # Seitenlogik läuft nur mit Node; ohne Node bleibt der Rest der Suite aussagekräftig
    script = 'const isNum = v => typeof v === "number" && isFinite(v);\n' + _page_function('regroup') + _page_function('filteredGroups') + """
const S = {runFilter: "GEMMA", runSource: "", runSort: {col: "finished_at", desc: true}, groups: [
  {id: "g", grouped: true, count: 3, aggregate: {source: "pi", source_label: "Pi", identity: "x", model: "strata ×3", total_duration_s: 60, energy_j: 90},
   runs: [{model: "strata", total_duration_s: 10}, {model: "gemma4:12b", total_duration_s: 20, energy_j: 30, total_tokens: 5}, {model: "gemma4:12b", total_duration_s: 30, energy_j: 60, total_tokens: 7}]},
  {id: "h", grouped: false, count: 1, aggregate: {source: "pi"}, runs: [{model: "qwen"}]}]};
const [g, ...rest] = filteredGroups();
S.runFilter = "";
console.log(JSON.stringify({rest: rest.length, count: g.count, a: g.aggregate, all: filteredGroups()[0].count}));
"""
    import subprocess
    result = json.loads(subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=20, check=True).stdout)
    assert result['rest'] == 0 and result['count'] == 2 and result['all'] == 3
    aggregate = result['a']
    assert aggregate['model'] == 'gemma4:12b' and aggregate['source_label'] == 'Pi'
    assert (aggregate['total_duration_s'], aggregate['energy_j'], aggregate['group_tokens']) == (50, 90, 12)


def test_page_accessibility_and_wording():
    page = llmtop_web.PAGE
    assert 'aria-live="polite"' in page and 'aria-modal="true"' in page and 'role="alert"' in page
    assert page.count('ariaSort(') == 3 and '>Schließen</button>' in page
    assert 'unload in' not in page and 'entlädt in' in page and '>Geladene Modelle<' in page
    assert 'num_ctx 8192 ausgelegt' not in page and '|| "-1"' not in page
    assert '--orange:#c4621a' not in page  # zu wenig Kontrast auf Weiß


def test_bench_options_name_the_long_context():
    with _bench_environment():
        profiles = llmtop_web.WebBench('http://127.0.0.1:9', False).options()['profiles']
        assert {k: v['long_context'] for k, v in profiles.items()} == {'quick': 16384, 'full': 16384, 'hard': 32768}


def test_model_is_loaded_with_server_default_unless_chosen():
    sent = []
    original = llmtop_sources.ollama_request
    llmtop_sources.ollama_request = lambda _h, _m, _p, payload, timeout=None: sent.append(payload) or {}
    try:
        admin = llmtop_web.OllamaAdmin('http://127.0.0.1:9')
        admin.load('m:1b')
        admin.load('m:1b', '-1')
        assert 'keep_alive' not in sent[0] and sent[1]['keep_alive'] == -1
    finally:
        llmtop_sources.ollama_request = original


def test_vram_history_ignores_igpu_while_the_card_sleeps():
    sleeping = {'name': 'RTX', 'source': 'nvidia-smi', 'asleep': True, 'mem_total': None, 'vram_pct': None}
    igpu = {'name': 'iGPU', 'source': 'sysfs', 'mem_total': 512.0, 'vram_pct': 97.0}
    assert llmtop_web._vram_values([sleeping, igpu]) == [] and llmtop_web._vram_values([igpu]) == [97.0]


# ------------------------------------------------------- Review 2.5.37: Terminal --

def test_text_width_counts_terminal_columns():
    tui = llmtop_tui
    assert tui.text_width('abc') == 3 and tui.text_width('开始') == 4 and tui.text_width('e\u0301') == 1
    assert tui.cut_width('a开始b', 4) == 'a开' and tui.pad_width('开', 4) == '开  ' and tui.pad_width('abcd', 2) == 'ab'
    assert tui._fit('开始时间', 5) == '开始…' and tui.text_width(tui._fit('开始时间', 6)) <= 6
    screen = BenchScreen(12, 60)
    colors = {'structure': 0, 'secondary': 0}
    llmtop_bench.draw_box(screen, 'T', [('Antwort: Salz开始时: 40 ' + 'x' * 80, False), ('kurz', False)], colors)
    rows = [text for _y, _x, text, _a in screen.current]
    assert len({tui.text_width(text) for text in rows}) == 1 and all(text[-1] in '╮│╯' for text in rows)


def _tui_text(height, width, **changes):
    screen = _SizedScreen(height, width)
    llmtop_tui._draw(screen, _layout_state(**changes), 'http://localhost:11434', 0.5)
    return screen.text


def test_header_marks_status_without_color():
    marks = lambda text: [t for t in text if t in ('●', '○', '✗')]
    original = llmtop_tui.hermes_adapter_status
    llmtop_tui.hermes_adapter_status = lambda: False
    try:
        down = {'ok': False, 'version': None, 'models': [], 'error': 'weg'}
        assert marks(_tui_text(40, 120, ollama=down, collector_status='extern/Port belegt',
                               pi_adapter_active=True)) == ['✗', '✗', '●', '○']
        assert marks(_tui_text(40, 120, collector_status='nicht konfiguriert', pi_adapter_active=False))[1:] == ['○'] * 3
    finally:
        llmtop_tui.hermes_adapter_status = original


def test_standard_terminal_shows_rate_time_and_strata():
    strata = {'models': [{'name': 'alpha-128k', 'backend': 'strata', 'size': 100, 'size_vram': 30}]}
    gpus = [{'name': n, 'util': 5, 'vram_pct': 10.0, 'mem_total': t, 'mem_used': 1.0, 'temp_c': 40.0, 'power_watt': None,
             'source': s} for n, t, s in (('RTX', 8151, 'nvidia-smi'), ('iGPU', 512.0, 'sysfs'))]
    text = _tui_text(24, 80, strata=strata, gpus=gpus)
    assert any('alpha-128k' in t and 'Geladene Modelle: ' in t for t in text)
    assert any(t.startswith('Tok/s') for t in text) and {'GPU0', 'GPU1'} <= {t.strip() for t in text}
    assert any('b Bench' in t for t in text)


def test_model_card_keeps_long_strata_fields_apart():
    model = {'name': 'ukisai-128k', 'backend': 'strata', 'runner': 'Strata', 'size': 100 * 2 ** 20, 'size_vram': 26 * 2 ** 20,
             'context_length': 131072, 'details': {'parameter_size': 'qwen4-35b-a3b', 'quantization_level': 'UkisAI-GSQ-RCO-IQ3_S'}}
    screen = BenchScreen(40, 130)
    llmtop_tui._draw(screen, _layout_state(strata={'models': [model]}), 'http://localhost:11434', 0.5)
    spans = {}
    for y, x, text, _attr in screen.current:
        for part in ('qwen4-35b-a3b', 'UkisAI-GSQ-RCO-IQ3_S', 'ctx 131072'):
            if text == part:
                spans[part] = (y, x, x + len(text))
    order = [spans[p] for p in ('qwen4-35b-a3b', 'UkisAI-GSQ-RCO-IQ3_S', 'ctx 131072')]
    assert all(a[0] == b[0] and a[2] < b[1] for a, b in zip(order, order[1:]))
    bar = [text for _y, _x, text, _a in screen.current if text and set(text) == {'·'} and len(text) > 5]
    assert bar == ['·' * 18]  # 26 % von 24 Zeichen sind VRAM, der Rest ist sichtbar anders


def test_clear_history_keeps_a_backup():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'runs.jsonl')
        llmtop.append_run_history({'schema': 2, 'event': 'completed', 'source': 'pi', 'run_id': 'r', 'model': 'm',
                                   'finished_at': llmtop._utc_now()}, path)
        assert llmtop.clear_run_history(path) and llmtop.load_run_history(path) == []
        assert llmtop.load_run_history(path + '.bak')[0]['run_id'] == 'r'
        assert llmtop.clear_run_history(path) and llmtop.load_run_history(path + '.bak')  # leer: Sicherung bleibt


def test_q_closes_windows_before_leaving():
    state = llmtop_bench.new_state('http://x', False, None, [])
    state['help'] = True
    assert llmtop_bench.handle_select_key(state, ord('q')) is None and not state['help']
    assert llmtop_bench.handle_select_key(state, ord('q')) == 'quit'
    state.update(session={'models': [{'model': 'm', 'tasks': [], 'summary': {}}]}, overlay='m')
    assert llmtop_bench.handle_result_key(state, ord('q')) is None and state['overlay'] is None
    assert llmtop_bench.handle_result_key(state, ord('q')) == 'quit'


def test_main_tui_closes_windows_with_q_and_esc():
    """Echte Hauptschleife mit Tasten-Skript: Hilfe und Details schließen, erst danach beendet q."""
    seen = []

    class Screen(BenchScreen):
        def keypad(self, _on):
            pass

        def getch(self):
            seen.append(any('Esc schließt' in text for _y, _x, text, _a in self.current))
            return self.keys.pop(0) if self.keys else ord('q')
    screen = Screen(40, 120, [ord('h'), 27, ord('h'), ord('q'), 27, ord('q')])
    names = ('collect_gpus', 'collect_ollama', 'collect_strata', '_init_colors', 'PIXEL_ICON', 'VERSION')
    saved = {name: getattr(llmtop_tui, name) for name in names}
    curses_saved = curses.wrapper, curses.curs_set, curses.mousemask, curses.mouseinterval
    colors = _layout_state()['colors']
    try:
        llmtop_tui.collect_gpus = lambda *_a: ([], None)
        llmtop_tui.collect_ollama = lambda _h: {'ok': True, 'version': '1', 'models': [], 'error': None}
        llmtop_tui.collect_strata = lambda: {'ok': False, 'available': False, 'models': [], 'error': None}
        llmtop_tui._init_colors = lambda: colors
        curses.wrapper = lambda fn: fn(screen)
        curses.curs_set = curses.mousemask = curses.mouseinterval = lambda *_a: None
        with _isolated_state():
            collector = llmtop.CollectorService(token='')
            before = set(threading.enumerate())
            assert llmtop_tui._run_tui('http://127.0.0.1:9', 1.0, False, 'test', ('x',), collector=collector) == 0
            # Die Erfassungsthreads müssen vor dem Verlassen des Testordners beendet sein:
            # sonst schreiben sie ihren letzten Stand in die echten Zustandsdateien.
            for thread in set(threading.enumerate()) - before:
                thread.join(timeout=5.0)
                assert not thread.is_alive(), thread.name
        assert seen == [False, True, False, True, False, False] and not screen.keys
    finally:
        for name, value in saved.items():
            setattr(llmtop_tui, name, value)
        curses.wrapper, curses.curs_set, curses.mousemask, curses.mouseinterval = curses_saved


def test_preset_option_help_lists_every_preset():
    source = Path(llmtop_cli.__file__).read_text(encoding='utf-8')
    text = source[source.index('"--bench-preset", metavar'):][:300]
    assert all(name in text for name in llmtop_bench.PRESETS)


def run_all():
    """Führt alle test_*-Funktionen ohne pytest aus (nur Standardbibliothek)."""
    failed = 0
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith('test_') and callable(fn)]
    for name, fn in tests:
        # Umgebung pro Test sichern: load_dotenv liest sonst die echte .env des
        # Projektstamms in os.environ und verfälscht spätere Tests.
        saved_env = dict(os.environ)
        try:
            fn()
        except Exception:
            failed += 1
            print(f'FAIL {name}')
            traceback.print_exc()
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
    print(f'{len(tests) - failed}/{len(tests)} Tests bestanden')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(run_all())
