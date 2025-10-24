"""
This module provides a parser for osu! beatmap files (.osu format v3/v4).

It defines the OsuBeatmap class, which can load, parse, and store
beatmap data, providing easy access to its different sections.
"""

import os

class OsuBeatmap:
    """
    A class to parse and store data from an .osu beatmap file.

    Attributes:
        general (dict): Stores key-value pairs from the [General] section.
        metadata (dict): Stores key-value pairs from the [Metadata] section.
        difficulty (dict): Stores key-value pairs from the [Difficulty] section.
        events (list): Stores raw string lines from the [Events] section.
        timing_points (list): Stores raw string lines from the [TimingPoints] section.
        hit_objects (list): Stores parsed dictionaries of hit objects.
    """

    def __init__(self, filepath: str):
        """
        Initializes and parses the beatmap file from the given filepath.

        Args:
            filepath: The full path to the .osu file.
        
        Raises:
            FileNotFoundError: If the specified file does not exist.
        """
        self.general = {}
        self.metadata = {}
        self.difficulty = {}
        self.events = []
        self.timing_points = []
        self.hit_objects = []

        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Beatmap file not found at: {filepath}")

        with open(filepath, 'r', encoding='utf-8') as f:
            self._parse_file_content(f.readlines())

    def _parse_file_content(self, lines: list[str]):
        """
        Internal method to parse the lines of the .osu file.

        Args:
            lines: A list of string lines from the file.
        """
        current_section = None
        for line in lines:
            line = line.strip()

            if not line or line.startswith('//'):
                continue

            if line.startswith('[') and line.endswith(']'):
                current_section = line[1:-1]
                continue

            try:
                if current_section == 'General':
                    key, value = line.split(':', 1)
                    self.general[key.strip()] = value.strip()
                
                elif current_section == 'Metadata':
                    key, value = line.split(':', 1)
                    self.metadata[key.strip()] = value.strip()
                
                elif current_section == 'Difficulty':
                    key, value = line.split(':', 1)
                    self.difficulty[key.strip()] = value.strip()
                
                elif current_section == 'Events':
                    self.events.append(line)
                
                elif current_section == 'TimingPoints':
                    parsed_point = self._parse_timing_point(line)
                    if parsed_point:
                        self.timing_points.append(parsed_point)
                
                elif current_section == 'HitObjects':
                    slider_multiplier = float(self.difficulty.get('SliderMultiplier', 1.0))
                    
                    # Need to get the object's time to find the correct timing point
                    try:
                        obj_time = int(line.split(',')[2])
                    except (IndexError, ValueError):
                        continue # Skip malformed line
                        
                    slider_ms_per_beat = self._get_active_slider_timing(obj_time)
                    
                    parsed_object = self._parse_hit_object(
                        line, slider_multiplier, slider_ms_per_beat
                    )
                    if parsed_object:
                        self.hit_objects.append(parsed_object)
            except Exception:
                # Silently skip malformed lines
                pass

    def _parse_timing_point(self, line: str) -> dict | None:
        """
        Parses a single line from the [TimingPoints] section.

        Args:
            line: The raw string line for one timing point.

        Returns:
            A dictionary containing the parsed data for the timing point,
            or None if parsing fails.
        """
        parts = line.split(',')
        if len(parts) < 2:
            return None
        
        try:
            value = float(parts[1])
            uninherited = value > 0
            
            return {
                'time': float(parts[0]),
                'value': value,
                'uninherited': uninherited
            }
        except ValueError:
            return None

    def _get_active_slider_timing(self, time: int) -> float:
        """
        Gets the effective milliseconds per beat for a slider at a specific time.

        This accounts for both uninherited (red) timing points and
        inherited (green) slider velocity changes.

        Args:
            time: The start time of the hit object in milliseconds.

        Returns:
            The effective milliseconds per beat for calculating slider duration.
        """
        last_uninherited_ms_per_beat = 1000.0  # Default BPM if no point is found
        slider_velocity_multiplier = 1.0
        
        for tp in self.timing_points:
            if tp['time'] > time:
                break
            
            if tp['uninherited']:
                last_uninherited_ms_per_beat = tp['value']
                slider_velocity_multiplier = 1.0 # Reset velocity on red line
            else:
                # Green line value is a negative multiplier
                slider_velocity_multiplier = -100.0 / tp['value']
                
        return last_uninherited_ms_per_beat / slider_velocity_multiplier

    def _parse_hit_object(self, line: str, slider_multiplier: float, slider_ms_per_beat: float) -> dict | None:
        """
        Parses a single line from the [HitObjects] section.

        Args:
            line: The raw string line for one hit object.

        Returns:
            A dictionary containing the parsed data for the hit object,
            or None if parsing fails.
        """
        parts = line.split(',')
        if len(parts) < 5:
            return None

        obj = {
            'x': int(parts[0]),
            'y': int(parts[1]),
            'time': int(parts[2]),
            'type_int': int(parts[3]),
            'hit_sound': int(parts[4]),
            'is_new_combo': False,
            'type_name': 'Unknown',
            'raw_line': line
        }

        type_int = obj['type_int']
        obj['is_new_combo'] = (type_int & 4) == 4
        
        base_type = type_int & (1 | 2 | 8) # Mask for Circle, Slider, Spinner

        if base_type == 1:
            obj['type_name'] = 'Circle'
            if len(parts) > 5:
                obj['hit_sample'] = parts[5]

        elif base_type == 2:
            obj['type_name'] = 'Slider'
            if len(parts) < 8:
                return None 
            
            curve_params = parts[5].split('|')
            curve_type = curve_params[0]
            curve_nodes = []
            for node in curve_params[1:]:
                node_parts = node.split(':')
                curve_nodes.append({'x': int(node_parts[0]), 'y': int(node_parts[1])})

            # Calculate slider end time
            repeats = int(parts[6])
            pixel_length = float(parts[7])
            
            base_slider_speed_px_per_beat = slider_multiplier * 100.0
            
            # Duration for one pass of the slider
            single_pass_duration_ms = (pixel_length / base_slider_speed_px_per_beat) * slider_ms_per_beat
            
            # Total duration is one-pass-duration * number-of-passes
            total_duration_ms = single_pass_duration_ms * repeats
            
            slider_end_time = obj['time'] + total_duration_ms

            obj['slider_params'] = {
                'curve_type': curve_type,
                'curve_nodes': curve_nodes,
                'repeats': repeats,
                'end_time': slider_end_time
            }
            if len(parts) > 8:
                obj['hit_sample'] = parts[8]

        elif base_type == 8:
            obj['type_name'] = 'Spinner'
            if len(parts) < 6:
                return None
            
            obj['end_time'] = int(parts[5])
            if len(parts) > 6:
                obj['hit_sample'] = parts[6]

        return obj

    def get_general_info(self) -> dict:
        """
        Gets general, metadata, and difficulty information about the beatmap.

        Returns:
            A dictionary containing the 'general', 'metadata', and
            'difficulty' dictionaries.
        """
        return {
            'general': self.general,
            'metadata': self.metadata,
            'difficulty': self.difficulty
        }

    def get_hit_objects(self) -> list[dict]:
        """
        Gets the fully parsed list of all hit objects from the beatmap.

        Each object in the list is a dictionary containing its properties,
        such as 'x', 'y', 'time', 'type_name', and type-specific data
        like 'slider_params' or 'end_time'.

        Returns:
            A list of hit object dictionaries.
        """
        return self.hit_objects