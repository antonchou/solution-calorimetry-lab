import argparse
import uvicorn
from .app import create_app
from .monitor import Monitor


def main():
    parser = argparse.ArgumentParser(description='只读 ESP32 加热实验监测平台')
    parser.add_argument('--mode', choices=['demo', 'serial', 'replay'], default='demo')
    parser.add_argument('--port', help='ESP32 USB 串口，如 /dev/ttyACM0')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--replay', help='串口 JSONL 记录文件')
    parser.add_argument('--db', default='data/monitor.sqlite3')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--http-port', type=int, default=8765)
    parser.add_argument('--max-gap-s', type=float, default=2.0)
    parser.add_argument('--ticks-period', type=int, default=1073741824)
    args = parser.parse_args()
    if args.mode == 'serial' and not args.port:
        parser.error('串口模式需要 --port')
    if args.mode == 'replay' and not args.replay:
        parser.error('回放模式需要 --replay')
    if args.max_gap_s <= 0 or args.ticks_period < 2 or args.ticks_period & (args.ticks_period - 1):
        parser.error('max-gap-s须为正，ticks-period须为2的幂')
    monitor = Monitor(mode=args.mode, db_path=args.db, port=args.port, baud=args.baud,
                      replay=args.replay, max_gap_s=args.max_gap_s, ticks_period=args.ticks_period)
    print(f'监测平台：http://{args.host}:{args.http_port}；模式：{args.mode}；不会控制加热棒')
    uvicorn.run(create_app(monitor), host=args.host, port=args.http_port, workers=1)


if __name__ == '__main__':
    main()
