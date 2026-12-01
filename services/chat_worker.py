"""A killable per-turn worker: the entire engine gets 120 seconds, no DB handles."""
import multiprocessing
import logging
import os
import sys
import traceback
import threading
import time
from fastapi import HTTPException

_capacity = threading.BoundedSemaphore(2)


def _report_slow_turn(thread_id):
    frame = sys._current_frames().get(thread_id)
    if frame is not None:
        stack = traceback.extract_stack(frame)
        logging.getLogger(__name__).warning('Diagnosis worker slow: %s', ' > '.join(
            f'{os.path.basename(item.filename)}:{item.lineno}:{item.name}' for item in stack[-24:]))


def _run(pipe, state, content):
    watchdog = threading.Timer(90, _report_slow_turn, args=(threading.get_ident(),))
    watchdog.daemon = True
    watchdog.start()
    try:
        from dataclasses import replace
        from agents.config import load_config
        from agents.chat_service import create_chat, send_message
        from agents.persistence import dict_to_session, session_to_dict
        from agents.state_codec import encode, decode
        bundle, _ = create_chat(replace(load_config(), show_reasoning=False, enable_agent_trace=False))
        bundle.session = dict_to_session(state)
        bundle.agent._last_pipeline_result = decode(state.get('_pipeline_result'))
        updated, reply, debug, sources, trace = send_message(bundle, content)
        updated.session.has_recommendation = updated.agent._last_pipeline_result is not None
        saved_state = session_to_dict(updated.session)
        saved_state['_pipeline_result'] = encode(updated.agent._last_pipeline_result)
        pipe.send({'state': saved_state, 'content': reply,
                   'metadata': {k: v for k, v in {'debug_trace': debug, 'data_sources': sources, 'reasoning_trace': trace}.items() if v is not None}})
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        logging.getLogger(__name__).error(
            'Diagnosis worker failed: type=%s location=%s:%s function=%s',
            type(exc).__name__, os.path.basename(frame.filename), frame.lineno, frame.name)
        pipe.send({'error': 'engine_failed'})
    finally:
        watchdog.cancel()
        pipe.close()


def run_turn(state, content, timeout=120):
    if not _capacity.acquire(blocking=False):
        raise HTTPException(503, {'code': 'failed', 'message': '상담 서버가 사용 중입니다. 잠시 후 다시 실행해주세요.'})
    ctx = multiprocessing.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_run, args=(send, state, content), daemon=True)
    started = False
    try:
        deadline = time.monotonic() + timeout
        process.start()
        started = True
        send.close()
        if not receive.poll(max(0, deadline-time.monotonic())):
            logging.getLogger(__name__).warning('Diagnosis worker timeout: limit=%ss', timeout)
            raise HTTPException(504, {'code': 'failed', 'message': f'{timeout}초 안에 상담을 완료하지 못했습니다. 다시 실행해주세요.'})
        result = receive.recv()
        if result.get('error'):
            raise HTTPException(502, {'code': 'failed', 'message': '상담 응답 생성에 실패했습니다.'})
        return result
    except EOFError:
        raise HTTPException(502, {'code': 'failed', 'message': '상담 처리 연결이 종료되었습니다.'}) from None
    finally:
        if started:
            process.join(timeout=0.1)
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)
                if process.is_alive():
                    process.kill()
                    process.join()
            process.close()
        receive.close()
        send.close()
        _capacity.release()
