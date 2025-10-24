"""
Osu! Bot G-Code Generator and Sender

This script loads an osu! beatmap, converts its hit objects into a
precisely timed G-code move plan, and sends it to a 3D printer.
All "click" actions are output to the console as text.

Assumes:
1. `parser.py` (containing OsuBeatmap class) is in the same directory.
2. The target .osu file (e.g., 'Scatmap.osu') is in the same directory.
3. The printer is homed and ready to accept G-code.
"""

import serial
import time
import sys
import math
from parser import OsuBeatmap  # Make sure your parser file is named parser.py

# --- CONFIGURATION CONSTANTS ---

# == Serial Connection ==
PRINTER_PORT = "/dev/ttyUSB0"
BAUD_RATE = 115200

# == Beatmap File ==
BEATMAP_FILE = 'Flaklpya.osu'

# == Printer Bed Mapping (in mm) ==
PRINTER_X_MIN = 0.0
PRINTER_Y_MIN = 0.0
PRINTER_X_MAX = 35.0
PRINTER_Y_MAX = 22.0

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
        print(f"Attempting to connect to printer at {port} at {baud} baud...")
        try:
            self.ser = serial.Serial(port, baud, timeout=2)
            print("Connected. Waiting for printer to initialize...")
            time.sleep(2)  # Wait for bootloader
            self.ser.read_all()  # Clear any welcome messages
            print("Printer connection established.")
        except serial.SerialException as e:
            print(f"\n--- ERROR ---")
            print(f"Failed to connect to printer on {port}.")
            print(f"Details: {e}")
            print("Please check your PRINTER_PORT, BAUD_RATE, and ensure no other software is connected.")
            raise

    def send(self, command: str):
        """
        Sends a single G-code command and waits for 'ok'.
        """
        if not self.ser or not self.ser.is_open:
            print("Error: Serial connection is not open.")
            return

        print(f"Sending: {command}")
        self.ser.write(command.encode('utf-8') + b'\n')

        response = ''
        start_time = time.time()
        while 'ok' not in response.lower():
            if self.ser.in_waiting > 0:
                response = self.ser.readline().decode('utf-8').strip()
                if response:
                    print(f"  Printer > {response}")
            
            if "error" in response.lower():
                print(f"!! Printer reported an error: {response}")
                print("!! Aborting.")
                raise Exception("Printer error")

            if time.time() - start_time > 10:
                print("!! Timeout: No 'ok' received in 10 seconds.")
                raise Exception("Printer timeout")

    def close(self):
        """
        Closes the serial connection.
        """
        if self.ser and self.ser.is_open:
            self.ser.close()
            print("Serial connection closed.")


# --- OSU! BOT CLASS ---

class OsuBot:
    """
    Generates and executes the G-code plan for a given beatmap.
    """
    def __init__(self, beatmap: OsuBeatmap):
        self.beatmap = beatmap
        self.action_plan = []  # Will store tuples of ('GCODE', cmd) or ('PRINT', msg)
        self.current_pos = {'x': 0.0, 'y': 0.0}
        self.last_time_ms = 0.0

    def _map_coords(self, osu_x: int, osu_y: int) -> tuple[float, float]:
        """
        Maps osu! pixel coordinates to printer mm coordinates.
        """
        x_frac = float(osu_x) / OSU_X_MAX
        printer_x = PRINTER_X_MIN + (x_frac * (PRINTER_X_MAX - PRINTER_X_MIN))

        y_frac = float(OSU_Y_MAX - osu_y) / OSU_Y_MAX
        printer_y = PRINTER_Y_MIN + (y_frac * (PRINTER_Y_MAX - PRINTER_Y_MIN))

        return (round(printer_x, 3), round(printer_y, 3))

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
        
        # All moves are at the constant Z_HOVER_HEIGHT
        cmd = f"G1 X{x} Y{y} F{feedrate:.3f}"
        self.action_plan.append(('GCODE', cmd))
        
        self.current_pos = {'x': x, 'y': y}

    def _add_print_action(self, message: str):
        """
        Adds a print action to the plan.
        """
        self.action_plan.append(('PRINT', message))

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

    def generate_plan(self):
        """
        Generates the full action plan from the beatmap.
        """
        print("Generating action plan...")
        hit_objects = self.beatmap.get_hit_objects()

        self.action_plan.append(('GCODE', "G90"))  # Set to absolute positioning
        self.current_pos = {'x': 0.0, 'y': 0.0} # Assume homed X, Y
        
        # Move to hover height
        self.action_plan.append(('GCODE', f"G1 Z{Z_HOVER_HEIGHT} F{INITIAL_MOVE_FEEDRATE}"))
        
        # Move to (0,0) at hover height
        self.action_plan.append(('GCODE', f"G1 X{PRINTER_X_MIN} Y{PRINTER_Y_MIN} F{INITIAL_MOVE_FEEDRATE}"))
        self.current_pos['x'] = PRINTER_X_MIN
        self.current_pos['y'] = PRINTER_Y_MIN

        self.last_time_ms = 0.0

        # --- Process all Hit Objects ---
        for obj in hit_objects:
            obj_start_ms = obj['time']
            obj_x_osu, obj_y_osu = obj['x'], obj['y']
            obj_x, obj_y = self._map_coords(obj_x_osu, obj_y_osu)

            # 1. Add the travel move to get to this object
            travel_time_ms = obj_start_ms - self.last_time_ms
            self._add_move(obj_x, obj_y, travel_time_ms)
            
            # 2. Perform the object's action
            obj_type = obj['type_name']
            
            if obj_type == 'Circle':
                self._add_print_action("PEN_DOWN")
                self._add_print_action("PEN_UP")
                self.last_time_ms = obj_start_ms # Tap time is negligible

            elif obj_type == 'Slider':
                params = obj['slider_params']
                slider_end_ms = params['end_time']
                slider_duration_ms = slider_end_ms - obj_start_ms
                repeats = params['repeats']
                single_pass_duration_ms = slider_duration_ms / repeats
                
                # "Press" down to start slider
                self._add_print_action("PEN_DOWN")
                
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
                        else: # 'L'
                            p_osu = self._get_linear_point(all_nodes_osu, t)
                        
                        p_x, p_y = self._map_coords(p_osu['x'], p_osu['y'])
                        
                        time_per_step = single_pass_duration_ms / SLIDER_INTERPOLATION_STEPS
                        self._add_move(p_x, p_y, time_per_step)

                # "Lift" up at end of slider
                self._add_print_action("PEN_UP")
                self.last_time_ms = slider_end_ms

            elif obj_type == 'Spinner':
                spinner_end_ms = obj['end_time']
                # Tap in the center
                self._add_print_action("PEN_DOWN")
                self._add_print_action("PEN_UP")
                # "Wait" by setting the last_time_ms to the end time
                self.last_time_ms = spinner_end_ms

        # --- Final move ---
        self.action_plan.append(('GCODE', f"G1 X{PRINTER_X_MIN} Y{PRINTER_Y_MIN} F{INITIAL_MOVE_FEEDRATE}"))
        print(f"Generated {len(self.action_plan)} actions.")

    def run(self, printer: PrinterConnection):
        """
        Sends the generated action plan to the printer.
        """
        if not self.action_plan:
            print("No action plan generated. Call generate_plan() first.")
            return

        print("\n--- Osu! Bot Starting ---")
        print(f"Total actions to send: {len(self.action_plan)}")
        print("The printer will now home itself and move to the start.")
        print("The beatmap will start playing immediately after.")
        try:
            input("Press Enter to begin sending... (Press Ctrl+C to abort) ")
        except KeyboardInterrupt:
            print("User cancelled.")
            return

        print("Sending plan... This will stream actions live.")
        start_time = time.time()
        
        try:
            for i, (action_type, value) in enumerate(self.action_plan):
                if action_type == 'GCODE':
                    printer.send(value)
                elif action_type == 'PRINT':
                    # Print the action to the console
                    print(f"\n*** {value} ***\n")
            
            print("\n--- Beatmap action plan sent successfully! ---")
            
        except Exception as e:
            print(f"An error occurred during sending: {e}")
        except KeyboardInterrupt:
            print("\nUser aborted sending.")
        finally:
            print(f"Total time: {time.time() - start_time:.2f} seconds")
            # Go back to a safe position
            printer.send(f"G1 X{PRINTER_X_MIN} Y{PRINTER_Y_MIN} F{INITIAL_MOVE_FEEDRATE}")
            printer.close()


# --- Main Execution ---

def main():
    """
    Main function to load files, initialize classes, and run the bot.
    """
    try:
        print(f"Loading beatmap: {BEATMAP_FILE}")
        beatmap = OsuBeatmap(BEATMAP_FILE)
    except FileNotFoundError:
        print(f"Error: Could not find beatmap file '{BEATMAP_FILE}'.")
        print("Please make sure 'parser.py' and '{BEATMAP_FILE}' are in the same directory.")
        return
    except Exception as e:
        print(f"An error occurred parsing the beatmap: {e}")
        return

    bot = OsuBot(beatmap)
    bot.generate_plan()

    try:
        printer = PrinterConnection(PRINTER_PORT, BAUD_RATE)
        bot.run(printer)
    except Exception as e:
        print(f"Failed to start bot: {e}")
        if 'printer' in locals() and locals()['printer'].ser:
            locals()['printer'].close()
    

if __name__ == "__main__":
    main()