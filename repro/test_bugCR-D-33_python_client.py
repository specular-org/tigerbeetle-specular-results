"""One request and one `await client.close()` with the published `tigerbeetle` Python package.

usage: python3 -I test_bugCR-D-33_python_client.py <site dir> <wait seconds>

<site dir> contains the package, e.g. from
`pip install --target <site dir> tigerbeetle==0.18.2 typing_extensions`.
test_bugCR-D-33_close_hang.py runs this under gdb to choose how the threads interleave.
"""
import asyncio
import faulthandler
import sys


async def main(tigerbeetle, wait_seconds):
    client = tigerbeetle.ClientAsync(cluster_id=0, replica_addresses="127.0.0.1:1")  # Nothing listens here.
    request = asyncio.create_task(client.lookup_accounts([1]))
    await asyncio.sleep(0)  # The task submits its request.

    # Neither asyncio timeouts nor signal handlers can interrupt close(): it blocks the event loop.
    # This timer runs outside of Python. It prints the stack of every thread and ends the process.
    faulthandler.dump_traceback_later(wait_seconds, exit=True, file=sys.stdout)
    await asyncio.wait_for(client.close(), timeout=1)
    faulthandler.cancel_dump_traceback_later()

    result, = await asyncio.gather(request, return_exceptions=True)
    print("client.close(): returned; request:", type(result).__name__)


if __name__ == "__main__":
    sys.path.append(sys.argv[1])
    import tigerbeetle
    print("tigerbeetle package:", tigerbeetle.__file__, flush=True)
    asyncio.run(main(tigerbeetle, int(sys.argv[2])))
