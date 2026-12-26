"""How long Sleep(1) takes in a process that asked for a 1 ms timer, by the state of its window."""
import ctypes
import statistics
import sys
import time
import tkinter

sleep = ctypes.windll.kernel32.Sleep


def measure(root, state):
    end = time.perf_counter() + 6
    while time.perf_counter() < end:
        root.update()
        sleep(10)
    times = []
    for _ in range(200):
        start = time.perf_counter()
        sleep(1)
        times.append((time.perf_counter() - start) * 1000)
    print(f"{state:34} median {statistics.median(times):5.1f} ms, max {max(times):5.1f} ms", flush=True)


print(sys.getwindowsversion(), flush=True)
root = tkinter.Tk()
root.geometry("400x300+100+100")
root.update()
measure(root, "window visible, nothing asked")
print("timeBeginPeriod(1) =", ctypes.windll.winmm.timeBeginPeriod(1))
measure(root, "window visible, 1 ms asked")
root.iconify()
measure(root, "window minimized, 1 ms asked")
root.deiconify()
measure(root, "window visible again, 1 ms asked")
cover = tkinter.Toplevel(root)
cover.overrideredirect(True)
cover.geometry("400x300+3000+3000")
root.withdraw()
measure(root, "window hidden, 1 ms asked")
