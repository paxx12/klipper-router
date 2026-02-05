#!/usr/bin/env python3
import asyncio
import json
import logging
import configparser
import argparse
import signal
from typing import Dict, Optional, Any, Callable

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger('klipper_router')


async def handle_gcode_script(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    target = params.get('target')
    script = params.get('script', '')

    if not target:
        return {'error': 'Missing target parameter'}

    conn = router.get_connection(target)
    if not conn:
        return {'error': f'Unknown target: {target}'}

    if not conn.ready:
        return {'error': f'Target {target} not ready'}

    try:
        await conn.run_gcode(script)
        return {'ok': True}
    except Exception as e:
        return {'error': str(e)}


async def handle_event_subscribe(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    event = params.get('event')
    gcode = params.get('gcode')
    callback_target = params.get('callback_target', source)
    callback_type = params.get('callback_type', 'gcode')

    if not all([event, gcode]):
        return {'error': 'Missing parameters: event, gcode required'}

    if event not in router.event_subscriptions:
        router.event_subscriptions[event] = []

    router.event_subscriptions[event].append({
        'source': source,
        'callback_target': callback_target,
        'callback_type': callback_type,
        'gcode': gcode
    })
    logger.info(f"[{source}] Registered global event: {event}")
    return {'ok': True}


async def handle_printers_list(router: 'KlipperRouter', source: str, data: dict) -> dict:
    return {
        'printers': [
            {
                'name': name,
                'connected': conn.connected,
                'ready': conn.ready
            }
            for name, conn in router.connections.items()
        ]
    }


async def handle_objects_query(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    target = params.get('target')
    objects = params.get('objects', {})

    if not target:
        return {'error': 'Missing target parameter'}

    conn = router.get_connection(target)
    if not conn:
        return {'error': f'Unknown target: {target}'}

    if not conn.ready:
        return {'error': f'Target {target} not ready'}

    try:
        result = await conn.send_request('objects/query', {'objects': objects})
        return result
    except Exception as e:
        return {'error': str(e)}


async def handle_objects_list(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    target = params.get('target')

    if not target:
        return {'error': 'Missing target parameter'}

    conn = router.get_connection(target)
    if not conn:
        return {'error': f'Unknown target: {target}'}

    if not conn.ready:
        return {'error': f'Target {target} not ready'}

    try:
        result = await conn.send_request('objects/list', {})
        return result
    except Exception as e:
        return {'error': str(e)}


async def handle_objects_subscribe(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    target = params.get('target')
    objects = params.get('objects', {})
    gcode_callback = params.get('gcode_callback')

    if not target:
        return {'error': 'Missing target parameter'}

    target_conn = router.get_connection(target)
    if not target_conn:
        return {'error': f'Unknown target: {target}'}

    if not target_conn.ready:
        return {'error': f'Target {target} not ready'}

    logging.debug(f"[{source}] Subscribing to objects on {target}: {objects}")

    try:
        result = await target_conn.send_request(
            'objects/subscribe',
            {
                'objects': objects,
                'response_template': {
                    'method': 'router/objects/update',
                    'target': source,
                    'gcode_callback': gcode_callback,
                }
            }
        )
        return result
    except Exception as e:
        return {'error': str(e)}


async def handle_objects_update(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    target = data.get('target')
    gcode_callback = data.get('gcode_callback')

    if not target:
        return {'ok': False, 'error': 'Missing target parameter'}

    target_conn = router.get_connection(target)
    if not target_conn or not target_conn.ready:
        return {'ok': False, 'error': 'Target connection not ready'}

    if gcode_callback:
        status = params.get('status', {})
        await target_conn._execute_gcode_callback(gcode_callback, status)

    return {'ok': True}


async def handle_event_trigger(router: 'KlipperRouter', source: str, data: dict) -> dict:
    params = data.get('params', {})
    event = params.get('event')
    context = params.get('context', {})

    if not event:
        return {'error': 'Missing event parameter'}

    if event not in router.event_subscriptions:
        return {'ok': True, 'triggered': 0}

    triggered = 0
    for sub in router.event_subscriptions[event]:
        gcode = sub['gcode']
        if context:
            for key, value in context.items():
                gcode = gcode.replace(f'{{{key}}}', str(value))

        target_conn = router.get_connection(sub['callback_target'])
        if target_conn and target_conn.ready:
            try:
                if sub['callback_type'] == 'webhook':
                    await target_conn.send_request(
                        'server.connection.webhook',
                        {'data': gcode}
                    )
                else:
                    await target_conn.run_gcode(gcode)
                triggered += 1
            except Exception as e:
                logger.error(f"Event callback failed: {e}")

    return {'ok': True, 'triggered': triggered}


ROUTER_METHODS: Dict[str, Callable] = {
    'router/gcode/script': handle_gcode_script,
    'router/event/subscribe': handle_event_subscribe,
    'router/event/trigger': handle_event_trigger,
    'router/printers/list': handle_printers_list,
    'router/objects/query': handle_objects_query,
    'router/objects/list': handle_objects_list,
    'router/objects/subscribe': handle_objects_subscribe,
    'router/objects/update': handle_objects_update,
}


class KlippyConnection:
    def __init__(self, name: str, sock_path: str, router: 'KlipperRouter'):
        self.name = name
        self.sock_path = sock_path
        self.router = router
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.request_id = 0
        self.pending_requests: Dict[int, asyncio.Future] = {}
        self.on_connect_gcode: Optional[str] = None
        self.connected = False
        self.ready = False
        self._read_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None

    async def connect(self):
        try:
            self.reader, self.writer = await asyncio.open_unix_connection(
                self.sock_path
            )
            self.connected = True
            logger.info(f"[{self.name}] Connected to {self.sock_path}")
            self._read_task = asyncio.create_task(self._read_loop())
            await self._identify()
        except Exception as e:
            logger.error(f"[{self.name}] Connection failed: {e}")
            self._schedule_reconnect()

    def _schedule_reconnect(self):
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self):
        await asyncio.sleep(2.0)
        if not self.connected:
            logger.info(f"[{self.name}] Attempting reconnect...")
            await self.connect()

    async def _identify(self):
        result = await self.send_request('info', {})
        if result is not None:
            logger.info(f"[{self.name}] Connected to klippy: {result.get('software_version')}")
            await self._subscribe_status()
            await self._register_methods()
            await self._update_state(result.get('state', 'startup'))

    async def _register_methods(self):
        for method in ROUTER_METHODS:
            await self.send_request(
                'register_remote_method',
                {
                    'response_template': {'method': method},
                    'remote_method': method
                }
            )
        logger.info(f"[{self.name}] Registered router methods")

    async def _subscribe_status(self):
        await self.send_request(
            'objects/subscribe',
            {
                'objects': {'webhooks': None},
                'response_template': {'method': 'status_update'}
            }
        )

    async def _update_state(self, state: str):
        logger.debug(f"[{self.name}] _update_state: state={state}, was_ready={self.ready}")
        was_ready = self.ready
        self.ready = state == 'ready'
        if self.ready and not was_ready:
            logger.info(f"[{self.name}] Klippy ready")
            if self.on_connect_gcode:
                await self.run_gcode(self.on_connect_gcode)
            await self._on_ready()
            await self._notify_others(f'ROUTER_ON_CONNECTED PRINTER={self.name}')
        elif not self.ready and was_ready:
            logger.warning(f"[{self.name}] Klippy not ready: {state}")
            await self._notify_others(f'ROUTER_ON_DISCONNECTED PRINTER={self.name}')

    async def _on_ready(self):
        try:
            await self.run_gcode('ROUTER_ON_READY')
        except Exception as e:
            logger.debug(f"[{self.name}] ROUTER_ON_READY: {e}")
        for conn in self.router.connections.values():
            if conn.name != self.name and conn.ready:
                try:
                    await self.run_gcode(f'ROUTER_ON_CONNECTED PRINTER={conn.name}')
                except Exception as e:
                    logger.error(f"[{self.name}] Failed to notify about {conn.name}: {e}")

    async def _notify_others(self, gcode: str):
        for conn in self.router.connections.values():
            if conn.name != self.name and conn.ready:
                try:
                    await conn.run_gcode(gcode)
                except Exception as e:
                    logger.error(f"[{conn.name}] Failed to notify: {e}")

    async def _read_loop(self):
        buffer = b''
        try:
            while self.connected:
                data = await self.reader.read(4096)
                if not data:
                    break
                buffer += data
                while b'\x03' in buffer:
                    msg, buffer = buffer.split(b'\x03', 1)
                    await self._handle_message(msg.decode('utf-8'))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[{self.name}] Read error: {e}")
        finally:
            await self._on_disconnect()

    async def _on_disconnect(self):
        was_ready = self.ready
        self.connected = False
        self.ready = False
        for fut in self.pending_requests.values():
            if not fut.done():
                fut.set_exception(ConnectionError("Disconnected"))
        self.pending_requests.clear()
        logger.warning(f"[{self.name}] Disconnected")
        if was_ready:
            await self._notify_others(f'ROUTER_ON_DISCONNECTED PRINTER={self.name}')
        self._schedule_reconnect()

    async def _handle_message(self, msg: str):
        try:
            data = json.loads(msg)
        except json.JSONDecodeError:
            logger.error(f"[{self.name}] Invalid JSON: {msg}")
            return

        logging.debug(f"[{self.name}] Received message: {data}")

        if 'id' in data and data['id'] in self.pending_requests:
            fut = self.pending_requests.pop(data['id'])
            if 'error' in data:
                fut.set_exception(Exception(data['error'].get('message', 'Unknown error')))
            else:
                fut.set_result(data.get('result'))
        elif 'method' in data:
            asyncio.create_task(self._handle_method_call(data))

    async def _handle_method_call(self, data: dict):
        method = data.get('method', '')
        params = data.get('params', {})
        request_id = data.get('id')

        if method == 'status_update':
            status = params.get('status', {})
            webhooks = status.get('webhooks', {})
            if 'state' in webhooks:
                await self._update_state(webhooks['state'])
            return

        if method in ROUTER_METHODS:
            handler = ROUTER_METHODS[method]
            result = await handler(self.router, self.name, data)
            logging.debug(f"[{self.name}] Sending response: {result}")
            if request_id is not None:
                await self._send_response(request_id, result)
            gcode_callback = params.get('gcode_callback')
            if gcode_callback:
                await self._execute_gcode_callback(gcode_callback, result)

    async def _execute_gcode_callback(self, gcode_callback: str, result: dict):
        try:
            gcode_params = self._encode_result_for_gcode(result)
            gcode = f"{gcode_callback} {gcode_params}".strip()
            await self.run_gcode(gcode)
        except Exception as e:
            logger.error(f"[{self.name}] gcode_callback failed: {e}")

    def _encode_result_for_gcode(self, result: dict, prefix: str = '') -> str:
        parts = []
        for key, value in result.items():
            param_name = f"{prefix}{key}".upper()
            if isinstance(value, dict):
                parts.append(self._encode_result_for_gcode(value, f"{param_name}_"))
            elif isinstance(value, list):
                parts.append(f"{param_name}_COUNT={len(value)}")
                for i, item in enumerate(value):
                    if isinstance(item, dict):
                        parts.append(self._encode_result_for_gcode(item, f"{param_name}_{i}_"))
                    else:
                        parts.append(f"{param_name}_{i}={self._encode_value(item)}")
            else:
                parts.append(f"{param_name}={self._encode_value(value)}")
        return ' '.join(p for p in parts if p)

    def _encode_value(self, value: Any) -> str:
        if value is None:
            return 'null'
        if isinstance(value, bool):
            return '1' if value else '0'
        if isinstance(value, (int, float)):
            return str(value)
        s = str(value).replace("'", "").replace('"', '').replace(' ', '_')
        return f"'{s}'" if s else "''"

    async def _send_response(self, request_id: int, result: Any):
        response = {'jsonrpc': '2.0', 'id': request_id, 'result': result}
        await self._send(response)

    async def send_request(self, method: str, params: dict = None) -> Any:
        if not self.connected:
            raise ConnectionError("Not connected")

        self.request_id += 1
        req_id = self.request_id
        request = {
            'jsonrpc': '2.0',
            'method': method,
            'id': req_id
        }
        if params:
            request['params'] = params

        fut = asyncio.get_event_loop().create_future()
        self.pending_requests[req_id] = fut

        logging.debug(f"[{self.name}] Sending request: {request}")
        await self._send(request)

        try:
            return await asyncio.wait_for(fut, timeout=30.0)
        except asyncio.TimeoutError:
            self.pending_requests.pop(req_id, None)
            raise TimeoutError(f"Request {method} timed out")

    async def _send(self, data: dict):
        if self.writer:
            msg = json.dumps(data) + '\x03'
            self.writer.write(msg.encode('utf-8'))
            await self.writer.drain()

    async def run_gcode(self, script: str):
        logging.debug(f"[{self.name}] run_gcode: '{script}'")
        return await self.send_request(
            'gcode/script',
            {'script': script}
        )

    async def close(self):
        self.connected = False
        if self._read_task:
            self._read_task.cancel()
        if self._reconnect_task:
            self._reconnect_task.cancel()
        if self.writer:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass


class KlipperRouter:
    def __init__(self, config_path: str):
        self.config_path = config_path
        self.connections: Dict[str, KlippyConnection] = {}
        self.event_subscriptions: Dict[str, list] = {}
        self._running = False

    def load_config(self):
        config = configparser.ConfigParser()
        config.read(self.config_path)

        for section in config.sections():
            if section.startswith('klippy '):
                name = section.split(' ', 1)[1]
                sock = config.get(section, 'sock')
                conn = KlippyConnection(name, sock, self)

                if config.has_option(section, 'on_connect'):
                    conn.on_connect_gcode = config.get(section, 'on_connect')

                self.connections[name] = conn
                logger.info(f"Loaded config for [{name}]: {sock}")

    def get_connection(self, name: str) -> Optional[KlippyConnection]:
        return self.connections.get(name)

    async def run(self):
        self._running = True
        self.load_config()

        connect_tasks = [conn.connect() for conn in self.connections.values()]
        await asyncio.gather(*connect_tasks, return_exceptions=True)

        logger.info("Klipper Router started")

        while self._running:
            await asyncio.sleep(1.0)

    async def shutdown(self):
        logger.info("Shutting down...")
        self._running = False
        close_tasks = [conn.close() for conn in self.connections.values()]
        await asyncio.gather(*close_tasks, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description='Klipper Router')
    parser.add_argument(
        '-c', '--config',
        default='/etc/klipper_router.cfg',
        help='Path to configuration file'
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable debug logging'
    )
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    router = KlipperRouter(args.config)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def signal_handler():
        loop.create_task(router.shutdown())

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, signal_handler)

    try:
        loop.run_until_complete(router.run())
    except KeyboardInterrupt:
        pass
    finally:
        loop.run_until_complete(router.shutdown())
        loop.close()


if __name__ == '__main__':
    main()
