"""The event loop that all dramatiq tasks share.

It lives outside alws/dramatiq/__init__.py because that module imports every
task module, so task modules importing the loop from it made import cycles.
"""

import asyncio

event_loop = asyncio.get_event_loop()
