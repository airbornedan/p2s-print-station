import unittest

import ambient
import slice as slicer

START = ";start\n  M140 S[bed_temperature_initial_layer_single] ; heat heatbed first\n  M993 A0 B0 C0\n"


def petg():
    return {"filament_type": ["PETG"], "fan_max_speed": ["90"], "fan_min_speed": ["40"],
            "close_fan_the_first_x_layers": ["3"], "textured_plate_temp": ["70"],
            "textured_plate_temp_initial_layer": ["70"], "additional_cooling_fan_speed": ["0"]}


class Ambient(unittest.TestCase):
    def test_idle_cool_bed_is_room(self):
        self.assertEqual(ambient.from_report({"bed_target_temper": 0, "bed_temper": 13.0}), 13.0)

    def test_warm_or_heating_bed_is_unknown(self):
        self.assertIsNone(ambient.from_report({"bed_target_temper": 0, "bed_temper": 49.0}))
        self.assertIsNone(ambient.from_report({"bed_target_temper": 70, "bed_temper": 20.0}))
        self.assertIsNone(ambient.from_report({}))


class Cold(unittest.TestCase):
    def test_auto_uses_the_room(self):
        self.assertTrue(slicer.cold_mode("auto", room=13)[0])
        self.assertFalse(slicer.cold_mode("auto", room=21)[0])
        self.assertTrue(slicer.cold_mode("on")[0])
        self.assertFalse(slicer.cold_mode("off")[0])

    def test_petg_cools_less_and_soaks(self):
        fil, mach = petg(), {"machine_start_gcode": START}
        slicer.make_cold(fil, mach)
        self.assertEqual((fil["fan_max_speed"], fil["fan_min_speed"]), (["40"], ["15"]))
        self.assertEqual(fil["close_fan_the_first_x_layers"], ["5"])
        self.assertEqual(fil["textured_plate_temp_initial_layer"], ["78"])
        g = mach["machine_start_gcode"]
        self.assertEqual(g.count("M400 S60 ; cold room"), slicer.SOAK_MIN)
        self.assertLess(g.index("heat heatbed first"), g.index("M190"), g)
        self.assertLess(g.index("M190"), g.index("M993"))

    def test_pla_keeps_part_fan(self):
        fil = {"filament_type": ["PLA"], "fan_max_speed": ["100"], "fan_min_speed": ["100"],
               "close_fan_the_first_x_layers": ["1"], "additional_cooling_fan_speed": ["70"]}
        slicer.make_cold(fil, {"machine_start_gcode": START})
        self.assertEqual(fil["fan_max_speed"], ["100"])
        self.assertEqual(fil["additional_cooling_fan_speed"], ["0"])
        self.assertEqual(fil["close_fan_the_first_x_layers"], ["2"])

    def test_changed_start_gcode_refuses(self):
        with self.assertRaises(SystemExit):
            slicer.make_cold(petg(), {"machine_start_gcode": "M140 S70\n"})


if __name__ == "__main__":
    unittest.main()
