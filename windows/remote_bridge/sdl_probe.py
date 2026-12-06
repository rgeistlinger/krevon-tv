"""Standalone SDL controller probe for the Windows games bring-up.

Isolates SDL from Krevon's web/queue layer to answer: does SDL read the
Xbox pad's BUTTON STATE on Windows, and if not, does a hint fix it?

Runs THREE ~10s phases back-to-back. MASH the controller continuously the
whole time (all buttons + d-pad + sticks). Each phase prints how many
rising-edge press events it saw:

  PHASE default          -> current player behavior (no hints)
  PHASE joystick_thread  -> SDL_HINT_JOYSTICK_THREAD=1 (SDL runs its own
                            input thread + Windows message pump)
  PHASE rawinput_off     -> SDL_JOYSTICK_RAWINPUT=0 + thread (force XInput)

Whichever phase shows presses is the fix to apply in libretro_input.

Run (player STOPPED so the pad is free), output to a file I can read:
  C:\\krevon-venv\\Scripts\\python.exe windows\\remote_bridge\\sdl_probe.py *> sdl_probe.txt
"""
import sys
import time
import ctypes as C

sys.path.insert(0, r"C:\krevon-src")
from krevon.qt import platform_compat as pc
pc.add_windows_dll_search_dirs()

SDL_INIT_GAMECONTROLLER = 0x2000


def _bind(s):
    s.SDL_SetHint.argtypes = [C.c_char_p, C.c_char_p]; s.SDL_SetHint.restype = C.c_int
    s.SDL_Init.argtypes = [C.c_uint32]; s.SDL_Init.restype = C.c_int
    s.SDL_Quit.argtypes = []
    s.SDL_NumJoysticks.restype = C.c_int
    s.SDL_IsGameController.argtypes = [C.c_int]; s.SDL_IsGameController.restype = C.c_int
    s.SDL_GameControllerOpen.argtypes = [C.c_int]; s.SDL_GameControllerOpen.restype = C.c_void_p
    s.SDL_GameControllerClose.argtypes = [C.c_void_p]
    s.SDL_GameControllerGetJoystick.argtypes = [C.c_void_p]; s.SDL_GameControllerGetJoystick.restype = C.c_void_p
    s.SDL_GameControllerGetButton.argtypes = [C.c_void_p, C.c_int]; s.SDL_GameControllerGetButton.restype = C.c_uint8
    s.SDL_JoystickNumButtons.argtypes = [C.c_void_p]; s.SDL_JoystickNumButtons.restype = C.c_int
    s.SDL_JoystickGetButton.argtypes = [C.c_void_p, C.c_int]; s.SDL_JoystickGetButton.restype = C.c_uint8
    s.SDL_JoystickGetAxis.argtypes = [C.c_void_p, C.c_int]; s.SDL_JoystickGetAxis.restype = C.c_int16
    s.SDL_PumpEvents.argtypes = []


def run_phase(name, hints, secs=10):
    s = C.CDLL("SDL2.dll")
    _bind(s)
    for k, v in hints.items():
        s.SDL_SetHint(k.encode(), v.encode())
    s.SDL_Init(SDL_INIT_GAMECONTROLLER)
    n = s.SDL_NumJoysticks()
    gc = None
    for i in range(n):
        if s.SDL_IsGameController(i):
            gc = s.SDL_GameControllerOpen(i); break
    if not gc:
        print(f"PHASE {name:14} controller NOT opened (NumJoysticks={n})")
        s.SDL_Quit(); return
    joy = s.SDL_GameControllerGetJoystick(gc)
    nb = s.SDL_JoystickNumButtons(joy)
    prev = [0] * max(nb, 16); pgc = [0] * 16; events = 0; axis_moves = 0
    paxis = [0] * 6
    t0 = time.time()
    while time.time() - t0 < secs:
        s.SDL_PumpEvents()
        for b in range(nb):
            v = s.SDL_JoystickGetButton(joy, b)
            if v and not prev[b]:
                events += 1
            prev[b] = v
        for b in range(16):
            v = s.SDL_GameControllerGetButton(gc, b)
            if v and not pgc[b]:
                events += 1
            pgc[b] = v
        for a in range(6):
            v = s.SDL_JoystickGetAxis(joy, a)
            if abs(v) > 20000 and abs(paxis[a]) <= 20000:
                axis_moves += 1
            paxis[a] = v
        time.sleep(0.004)
    print(f"PHASE {name:14} press_events={events}  axis_moves={axis_moves}  (rawButtons={nb})")
    s.SDL_GameControllerClose(gc)
    s.SDL_Quit()


print("MASH the controller continuously for ~35s (buttons + d-pad + sticks)...")
print("=" * 60)
run_phase("default", {})
run_phase("joystick_thread", {"SDL_JOYSTICK_THREAD": "1"})
run_phase("rawinput_off", {"SDL_JOYSTICK_RAWINPUT": "0", "SDL_JOYSTICK_THREAD": "1"})
print("=" * 60)
print("DONE. The phase(s) with press_events > 0 = the working config.")
