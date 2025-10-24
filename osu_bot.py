"""
Osu! Bot G-Code Generator and Sender

This script loads an osu! beatmap, converts its hit objects into a
precisely timed G-code move plan, and sends it to a 3D printer
in real-time while simulating keyboard clicks.

Assumes:
1. `parser.py` (containing OsuBeatmap class) is in the same directory.
2. The target .osu file (e.g., 'Scatman.osu') is in the same directory.
3. The printer is homed and ready to accept G-code.
4. `pynput` is installed: pip install pynput
5. `colorama` is installed: pip install colorama
"""

import serial
import time
import sys
import math
import logging
from colorama import init, Fore, Style
from parser import OsuBeatmap  # Ensure your parser file is named parser.py
from pynput.keyboard import Controller, Key

# --- CONFIGURATION CONSTANTS ---

# == Serial Connection ==
PRINTER_PORT = "/dev/ttyUSB0"
BAUD_RATE = 115200

# == Beatmap File ==
BEATMAP_FILE = 'Flaklpya.osu'

# == Keyboard Key ==
# The key to press for clicks, sliders, and spinners.
KEY_TO_PRESS = 'x'

# == Start Delay ==
# Delay in seconds after homing before the bot starts.
START_DELAY_S = 5 # Reduced from 10 as per your file

# == Printer Bed Mapping (in mm) ==
PRINTER_X_MIN = 0.0
PRINTER_Y_MIN = 0.0
PRINTER_X_MAX = 37.0
PRINTER_Y_MAX = 21.0

# == Osu! Playfield Mapping ==
OSU_X_MAX = 512.0
OSU_Y_MAX = 384.0

# == Z-Axis Hover Height (in mm) ==
# The single, constant Z height for all travel and slider moves.
Z_HOVER_HEIGHT = 5.0

# == Move Speed Limits (mm/min) ==
MAX_FEEDRATE = 12000.0  # 200 mm/s
INITIAL_MOVE_FEEDRATE = 6000.0
SLIDER_INTERPOLATION_STEPS = 10

# --- Logger Setup ---
logger = logging.getLogger('OsuBot')

def setup_logging():
    """Sets up a colored logger."""
    init(autoreset=True)  # Initialize Colorama
    logger.setLevel(logging.INFO)
    
    # Create console handler
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    
    # Create formatter
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    
    # Add formatter to ch
    ch.setFormatter(formatter)
    
    # Add ch to logger
    if not logger.handlers:
        logger.addHandler(ch)

# --- PRINTER CONNECTION CLASS ---

class PrinterConnection:
    """
    Handles the serial connection and G-code sending to the printer.
    """

    def __init__(self, port: str, baud: int):
        """
        Initializes and opens the serial connection.
        """
        self.port = port
        self.baud = baud
        self.ser = None
        logger.info(f"Attempting to connect to printer at {port} at {baud} baud...")
        try:
            self.ser = serial.Serial(port, baud, timeout=2)
            logger.info("Connected. Waiting for printer to initialize...")
            time.sleep(2)  # Wait for bootloader
            self.ser.read_all()  # Clear any welcome messages
            logger.info("Printer connection established.")
        except serial.SerialException as e:
            logger.error(f"\n--- ERROR ---")
            logger.error(f"Failed to connect to printer on {port}.")
            logger.error(f"Details: {e}")
            logger.error("Please check your PRINTER_PORT, BAUD_RATE, and ensure no other software is connected.")
            raise

    def send(self, command: str):
        """
        Sends a single G-code command and waits for 'ok'.
        """
        if not self.ser or not self.ser.is_open:
            logger.error("Serial connection is not open.")
            return

        logger.info(f"Sending G-code: {Fore.CYAN}{command}")
        self.ser.write(command.encode('utf-8') + b'\n')

        response = ''
        start_time = time.time()
        while 'ok' not in response.lower():
            if self.ser.in_waiting > 0:
                response = self.ser.readline().decode('utf-8').strip()
                if response:
                    logger.debug(f"  Printer > {response}")
            
            if "error" in response.lower():
                logger.error(f"!! Printer reported an error: {response}")
                logger.error("!! Aborting.")
                raise Exception("Printer error")

            if time.time() - start_time > 10:
                logger.error("!! Timeout: No 'ok' received in 10 seconds.")
                raise Exception("Printer timeout")

    def close(self):
        """
        Closes the serial connection.
        """
        if self.ser and self.ser.is_open:
            self.ser.close()
            logger.info("Serial connection closed.")


# --- OSU! BOT CLASS ---

class OsuBot:
    """
    Generates and executes the G-code plan for a given beatmap.
    """
    def __init__(self, beatmap: OsuBeatmap):
        self.beatmap = beatmap
        self.action_plan = []  # Stores tuples of (ACTION_TYPE, value, obj_type)
        self.current_pos = {'x': 0.0, 'y': 0.0}
        self.last_time_ms = 0.0
        self.keyboard = Controller()

    def _map_coords(self, osu_x: int, osu_y: int) -> tuple[float, float]:
        """
        Maps osu! pixel coordinates to printer mm coordinates.
        """
        x_frac = float(osu_x) / OSU_X_MAX
        printer_x = PRINTER_X_MIN + (x_frac * (PRINTER_X_MAX - PRINTER_X_MIN))

        y_frac = float(OSU_Y_MAX - osu_y) / OSU_Y_MAX
        printer_y = PRINTER_Y_MIN + (y_frac * (PRINTER_Y_MAX - PRINTER_Y_MIN))

        return (round(printer_x, 3), round(printer_y, 3))

    def _add_action(self, action_type: str, value, obj_type_str: str = ""):
        """
        Adds a G-code or Keyboard action to the plan.
        'value' can be a string (for Gcode) or a Key (for pynput).
        """
        self.action_plan.append((action_type, value, obj_type_str))

    def _add_move(self, x: float, y: float, time_delta_ms: float):
        """
        Calculates feedrate and adds a G1 X-Y move to the plan.
        """
        dist_x = x - self.current_pos['x']
        dist_y = y - self.current_pos['y']
        
        dist_xy = math.sqrt(dist_x**2 + dist_y**2)

        if dist_xy == 0:
            return  # No move needed

        feedrate = MAX_FEEDRATE
        if time_delta_ms > 0:
            speed_mms = dist_xy / (time_delta_ms / 1000.0)
            feedrate = min(speed_mms * 60.0, MAX_FEEDRATE)
        elif time_delta_ms <= 0:
            # Time delta is zero or negative, move as fast as possible
            feedrate = MAX_FEEDRATE
        
        # All moves are at the constant Z_HOVER_HEIGHT
        cmd = f"G1 X{x} Y{y} F{feedrate:.3f}"
        self._add_action('GCODE', cmd)
        
        self.current_pos = {'x': x, 'y': y}

    def _get_bezier_point(self, points: list[dict], t: float) -> dict:
        """
        Recursively calculates a point on a Bézier curve.
        """
        if len(points) == 1:
            return points[0]
        new_points = []
        for i in range(len(points) - 1):
            x = (1 - t) * points[i]['x'] + t * points[i+1]['x']
            y = (1 - t) * points[i]['y'] + t * points[i+1]['y']
            new_points.append({'x': x, 'y': y})
        return self._get_bezier_point(new_points, t)
    
    def _get_linear_point(self, points: list[dict], t: float) -> dict:
        """
        Calculates a point on a multi-segment linear curve.
        """
        total_segments = len(points) - 1
        if total_segments == 0:
            return points[0]
            
        segment_index = int(t * total_segments)
        if segment_index >= total_segments:
            return points[-1]
            
        segment_t = (t * total_segments) - segment_index
        p0 = points[segment_index]
        p1 = points[segment_index + 1]
        
        x = (1 - segment_t) * p0['x'] + segment_t * p1['x']
        y = (1 - segment_t) * p0['y'] + segment_t * p1['y']
        return {'x': x, 'y': y}

    def _process_hit_object(self, obj):
        """
        Adds all the necessary actions for a single hit object
        (clicks, presses, moves, releases) and updates last_time_ms.
        """
        obj_type = obj['type_name']
        
        if obj_type == 'Circle':
            self._add_action('CLICK', KEY_TO_PRESS, 'Circle')
            self.last_time_ms = obj['time'] # Click is instant

        elif obj_type == 'Slider':
            params = obj['slider_params']
            slider_end_ms = params['end_time']
            slider_duration_ms = slider_end_ms - obj['time']
            repeats = params['repeats']
            
            # Avoid division by zero if repeats is 0 for some reason
            if repeats == 0:
                repeats = 1
                
            single_pass_duration_ms = slider_duration_ms / repeats
            
            # Press key to start slider
            self._add_action('PRESS', KEY_TO_PRESS, 'Slider')
            
            obj_x_osu, obj_y_osu = obj['x'], obj['y']
            all_nodes_osu = [{'x': obj_x_osu, 'y': obj_y_osu}] + params['curve_nodes']

            # Generate moves for each slider pass
            for i in range(repeats):
                is_reverse = (i % 2 == 1)
                
                for step in range(1, SLIDER_INTERPOLATION_STEPS + 1):
                    t = step / SLIDER_INTERPOLATION_STEPS
                    if is_reverse:
                        t = 1.0 - t
                    
                    if params['curve_type'] == 'B':
                        p_osu = self._get_bezier_point(all_nodes_osu, t)
                    else: # 'L' or 'P'
                        p_osu = self._get_linear_point(all_nodes_osu, t)
                    
                    p_x, p_y = self._map_coords(p_osu['x'], p_osu['y'])
                    
                    time_per_step = single_pass_duration_ms / SLIDER_INTERPOLATION_STEPS
                    self._add_move(p_x, p_y, time_per_step)

            # Release key at end of slider
            self._add_action('RELEASE', KEY_TO_PRESS, 'Slider')
            self.last_time_ms = slider_end_ms

        elif obj_type == 'Spinner':
            spinner_end_ms = obj['end_time']
            spinner_duration_ms = spinner_end_ms - obj['time']
            
            # Press key
            self._add_action('PRESS', KEY_TO_PRESS, 'Spinner')
            
            # Add a G4 Dwell (wait) command for the duration
            if spinner_duration_ms > 0:
                self._add_action('GCODE', f"G4 P{spinner_duration_ms:.0f}")
            
            # Release key
            self._add_action('RELEASE', KEY_TO_PRESS, 'Spinner')
            
            # Set time to the end of the spinner
            self.last_time_ms = spinner_end_ms

    def generate_plan(self):
        """
        Generates the full action plan from the beatmap.
        """
        logger.info("Generating action plan...")
        hit_objects = self.beatmap.get_hit_objects()
        if not hit_objects:
            logger.warning("No hit objects found.")
            return

        # --- Set initial position to center ---
        center_x = (PRINTER_X_MIN + PRINTER_X_MAX) / 2.0
        center_y = (PRINTER_Y_MIN + PRINTER_Y_MAX) / 2.0
        self.current_pos = {'x': center_x, 'y': center_y}
        logger.info(f"Setting initial bot position to center: ({center_x:.3f}, {center_y:.3f})")
        
        # --- Move to First Note ---
        first_obj = hit_objects[0]
        first_obj_x, first_obj_y = self._map_coords(first_obj['x'], first_obj['y'])
        
        # The first move's duration is the time of the first note.
        time_to_first = first_obj['time']
        logger.info(f"First move (from center) to ({first_obj_x}, {first_obj_y}) will take {time_to_first:.0f}ms.")
        self._add_move(first_obj_x, first_obj_y, time_to_first)
        
        # Process the first object
        self._process_hit_object(first_obj) # This will set self.last_time_ms

        # --- Process Remaining Hit Objects ---
        logger.info(f"Processing {len(hit_objects) - 1} remaining objects...")
        for obj in hit_objects[1:]:
            obj_start_ms = obj['time']
            obj_x, obj_y = self._map_coords(obj['x'], obj['y'])
            
            travel_time_ms = obj_start_ms - self.last_time_ms
            
            if travel_time_ms < 0:
                logger.warning(f"Negative travel time ({travel_time_ms:.0f}ms) at t={obj_start_ms}. Moving at max speed.")
                travel_time_ms = 1.0 # Use 1ms to trigger max feedrate calculation
                
            self._add_move(obj_x, obj_y, travel_time_ms)
            self._process_hit_object(obj)

        # --- Final move (back to 0,0) ---
        self._add_action('GCODE', f"G1 X{PRINTER_X_MIN} Y{PRINTER_Y_MIN} F{INITIAL_MOVE_FEEDRATE}")
        logger.info(f"Generated {len(self.action_plan)} actions.")

    def run(self, printer: PrinterConnection):
        """
        Sends the generated action plan to the printer.
        """
        if not self.action_plan:
            logger.error("No action plan generated. Call generate_plan() first.")
            return

        logger.info(f"Total actions to send: {len(self.action_plan)}")
        logger.warning(f"THIS SCRIPT WILL TAKE CONTROL OF YOUR KEYBOARD TO PRESS '{KEY_TO_PRESS}'.")
        
        logger.info(f"{Fore.YELLOW}Script will HOME printer and start in {START_DELAY_S + 5}s.")
        logger.info(f"{Fore.YELLOW}CLICK ON THE OSU! WINDOW NOW! You have 5 seconds...{Style.RESET_ALL}")
        time.sleep(5) # Fixed grace period
        logger.info("Grace period over. Homing printer...")

        start_time = None 
        try:
            logger.info("Setting absolute positioning... (G90)")
            printer.send("G90")
            logger.info(f"Moving to hover height... (G1 Z{Z_HOVER_HEIGHT})")
            printer.send(f"G1 Z{Z_HOVER_HEIGHT} F{INITIAL_MOVE_FEEDRATE}")
            
            # --- Move to center BEFORE countdown ---
            center_x = (PRINTER_X_MIN + PRINTER_X_MAX) / 2.0
            center_y = (PRINTER_Y_MIN + PRINTER_Y_MAX) / 2.0
            logger.info(f"Moving to center ({center_x:.3f}, {center_y:.3f})...")
            printer.send(f"G1 X{center_x:.3f} Y{center_y:.3f} F{INITIAL_MOVE_FEEDRATE}")
            
            # --- Countdown ---
            logger.info(f"{Fore.GREEN}At center. Starting in {START_DELAY_S}s. GET READY!{Style.RESET_ALL}")
            for i in range(START_DELAY_S, 0, -1):
                logger.info(f"{Fore.GREEN}{i}...{Style.RESET_ALL}")
                time.sleep(1)
            logger.info(f"{Fore.GREEN}GO!{Style.RESET_ALL}")

            # --- Use Key.enter to start the song ---
            self.keyboard.press(Key.enter)
            self.keyboard.release(Key.enter)
            time.sleep(3)  # Short delay to ensure osu! registers the start

            # --- Run Action Plan ---
            logger.info("Sending action plan...")
            start_time = time.time()

            for i, (action_type, value, obj_type) in enumerate(self.action_plan):
                
                if action_type == 'GCODE':
                    printer.send(value)
                
                elif action_type == 'CLICK':
                    logger.info(f"{Fore.GREEN}*** ACTION: CLICK {value} (Circle) ***{Style.RESET_ALL}")
                    self.keyboard.press(value)
                    time.sleep(0.01) # Short delay for reliability
                    self.keyboard.release(value)
                
                elif action_type == 'PRESS':
                    color = Fore.YELLOW if obj_type == 'Slider' else Fore.MAGENTA
                    logger.info(f"{color}*** ACTION: PRESS {value} ({obj_type}) ***{Style.RESET_ALL}")
                    self.keyboard.press(value)
                
                elif action_type == 'RELEASE':
                    color = Fore.YELLOW if obj_type == 'Slider' else Fore.MAGENTA
                    logger.info(f"{color}*** ACTION: RELEASE {value} ({obj_type}) ***{Style.RESET_ALL}")
                    self.keyboard.release(value)
            
            logger.info(f"{Fore.GREEN}--- Beatmap action plan sent successfully! ---{Style.RESET_ALL}")
            
        except Exception as e:
            logger.error(f"An error occurred during sending: {e}")
        except KeyboardInterrupt:
            logger.warning("\nUser aborted sending.")
        finally:
            if start_time:
                logger.info(f"Total time: {time.time() - start_time:.2f} seconds")
            
            # Go back to a safe position (0,0)
            logger.info("Moving to safe position (0,0) and closing connection...")
            printer.send(f"G1 X{PRINTER_X_MIN} Y{PRINTER_Y_MIN} F{INITIAL_MOVE_FEEDRATE}")
            printer.close()
            # Ensure all keys are released
            self.keyboard.release(KEY_TO_PRESS)
            try:
                self.keyboard.release(Key.enter) # Just in case
            except:
                pass


# --- Main Execution ---

def main():
    """
    Main function to load files, initialize classes, and run the bot.
    """
    setup_logging()
    try:
        logger.info(f"Loading beatmap: {BEATMAP_FILE}")
        # This assumes OsuBeatmap is in a file named 'parser.py'
        # If your parser file is 'osu_beatmap_parser.py',
        # change the import at the top of this file.
        beatmap = OsuBeatmap(BEATMAP_FILE)
    except FileNotFoundError:
        logger.error(f"Error: Could not find beatmap file '{BEATMAP_FILE}'.")
        logger.error(f"Please make sure 'parser.py' and '{BEATMAP_FILE}' are in the same directory.")
        return
    except NameError:
        logger.error("Error: Could not find OsuBeatmap class.")
        logger.error("Make sure your parser file is named 'parser.py' or update the import statement at the top of this script.")
        return
    except Exception as e:
        logger.error(f"An error occurred parsing the beatmap: {e}")
        return

    bot = OsuBot(beatmap)
    bot.generate_plan()

    try:
        printer = PrinterConnection(PRINTER_PORT, BAUD_RATE)
        bot.run(printer)
    except Exception as e:
        logger.error(f"Failed to start bot: {e}")
        if 'printer' in locals() and locals()['printer'].ser:
            locals()['printer'].close()
    

if __name__ == "__main__":
    main()

