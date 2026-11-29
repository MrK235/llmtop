import curses
import json
import os
import sys
import tempfile
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path

import llmtop_adapters
import llmtop_metrics as llmtop
import llmtop_tui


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


def test_run_history_defaults_to_hundred():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'runs.jsonl'
        records = []
        for index in range(502):
            stamp = f'2026-10-31T18:{index % 60:02d}:00Z'
            records.append({
                'schema': 2, 'run_id': str(index), 'source': 'open-webui',
                'model': 'model', 'status': 'completed',
                'started_at': stamp, 'updated_at': stamp, 'finished_at': stamp,
                'prompt_tokens': index, 'output_tokens': 1,
            })
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        result = llmtop.load_run_history(path)
        assert len(result) == 500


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
    assert overlay_text.rindex("Zeit    ") > overlay_text.rindex("Modell  ")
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
    interval_text = "-/+ intervall 2.0s"
    assert (interval_text, 120 - len(interval_text) - 1) in screen.positions
    assert any(text.startswith("q quit   r reload   o setup   x sudo   c clear   ▴▾ return   ↑↓ cursor   h help")
               for text in screen.text)
    assert ("▴", colors["structure"]) in screen.calls
    assert ("▾", colors["structure"]) in screen.calls
    assert ("↑", colors["structure"]) in screen.calls
    assert ("↓", colors["structure"]) in screen.calls
    assert ("Ollama vtest", 17) in screen.calls
    # Statuszeile: Ollama verbunden (grün), WebUI-Collector nicht aktiv (rot).
    assert ("●", 18) in screen.calls
    assert ("●", 19) in screen.calls
    assert ("Ollama", 17) in screen.calls
    assert ("WebUI", 17) in screen.calls
    assert any(text.startswith("── System ") and x == 0 for text, x in screen.positions)
    assert any(text.startswith("CPU") and x == 1 for text, x in screen.positions)
    assert any(text == "1B" and x == 17 for text, x in screen.positions)
    assert any("VRAM/RAM" in text for text in screen.text)
    assert ("   50 %", 16) in screen.calls
    assert ("0 / 0 MiB", 17) in screen.calls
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
    assert (" 20%", 18) in screen.calls
    assert ("20/100", colors["structure"]) in screen.calls
    assert ("[            ] n/a", 20) in screen.calls
    assert ("n/a               ", 21) in screen.calls
    assert any(text.startswith("01.01 00:00") and attr == 21
               for text, attr in screen.calls)


def run_all():
    """Führt alle test_*-Funktionen ohne pytest aus (nur Standardbibliothek)."""
    failed = 0
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith('test_') and callable(fn)]
    for name, fn in tests:
        try:
            fn()
        except Exception:
            failed += 1
            print(f'FAIL {name}')
            traceback.print_exc()
    print(f'{len(tests) - failed}/{len(tests)} Tests bestanden')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(run_all())
