"""ESP32-S3 / MicroPython: ADS1256 voltage, shunt current and power monitor,
with a DS18B20 solution temperature probe.

Assumes a 7.68 MHz ADS1256 clock and a 2.5 V differential reference.
Check GPIO assignments and actual module schematic before powering up.
Never connect 15 V directly to any ADC input.
"""
from machine import Pin, SoftSPI
import onewire
import ds18x20
import time
import json

# Actual ESP32-S3 wiring verified by the user's register write/read test.
PIN_SCK = 18
PIN_MOSI = 6
PIN_MISO = 13
PIN_CS = 5
PIN_DRDY = 16
PIN_RESET = None  # Module has no exposed RESET. PDWN is not driven here.

POS_INPUT = 7             # AIN7
NEG_INPUT = 8             # 8 = AINCOM; use 6 ONLY if negative lead is on AIN6.
VREF_VOLTS = 2.500000     # Actual voltage VREFP - VREFN, not module supply.
PGA = 1                  # This program configures gain 1.
AVERAGE_SAMPLES = 10     # 100 SPS / 10 samples: approximately 10 outputs/s.

# Keep 1.0 for direct low-voltage measurement.
# For a VERIFIED divider use (Rtop + Rbottom) / Rbottom, e.g. 6.0.
# This setting does NOT protect the input or create a physical divider.
DIVIDER_RATIO = 5.0
ZERO_OFFSET_V = 0.0      # ADC-input-referred measured zero offset.
CAL_GAIN = 1.0           # Calibration slope, initially 1.

# DS18B20 solution temperature. DQ must have a 4.7 kOhm pull-up to 3V3.
TEMP_PIN = 4
TEMP_MAX_AGE_MS = 3000
TEMP_RANGE_C = (-10.0, 100.0)
TEMP_RESOLUTION_BITS = 12
TEMP_CONFIG = 0x7F        # 12-bit, 0.0625 C, 750 ms conversion


def _log(level, message):
    print('# %s %s' % (level, message))


def _hex(data):
    return ''.join(['%02x' % value for value in data])


class ADS1256:
    def __init__(self):
        self.cs = Pin(PIN_CS, Pin.OUT, value=1)
        self.drdy = Pin(PIN_DRDY, Pin.IN)
        self.reset = (Pin(PIN_RESET, Pin.OUT, value=1)
                      if PIN_RESET is not None else None)
        self.spi = SoftSPI(baudrate=100000, polarity=0, phase=1,
                       sck=Pin(PIN_SCK), mosi=Pin(PIN_MOSI),
                       miso=Pin(PIN_MISO))

    def wait_ready(self, timeout_ms=1500):
        started = time.ticks_ms()
        while self.drdy.value() != 0:
            if time.ticks_diff(time.ticks_ms(), started) >= timeout_ms:
                raise OSError('ADS1256 DRDY timeout: check supply, clock, RESET, SYNC and wiring')
            time.sleep_us(50)

    def command(self, value):
        self.cs.value(0)
        try:
            time.sleep_us(2)
            self.spi.write(bytes([value]))
            time.sleep_us(10)
        finally:
            self.cs.value(1)

    def read_registers(self, address, count):
        self.wait_ready()
        self.cs.value(0)
        try:
            time.sleep_us(2)
            self.spi.write(bytes([0x10 | address, count - 1]))
            time.sleep_us(10)  # t6 >= 50 CLKIN cycles at 7.68 MHz.
            return self.spi.read(count, 0xFF)
        finally:
            self.cs.value(1)
            time.sleep_us(10)

    def configure(self):
        if POS_INPUT not in range(8) or NEG_INPUT not in range(9):
            raise ValueError('Input must be AIN0..7; negative may also be AINCOM=8')
        if PGA != 1 or VREF_VOLTS <= 0 or AVERAGE_SAMPLES < 1:
            raise ValueError('This configuration requires PGA=1, positive VREF and sample count')
        if self.reset is not None:
            self.reset.value(0)
            time.sleep_ms(2)
            self.reset.value(1)
        else:
            self.command(0x0F)  # Exit any previous continuous-read mode.
            self.command(0xFE)  # RESET
        time.sleep_ms(100)
        self.wait_ready(2000)
        self.command(0x0F)  # SDATAC: use explicit RDATA commands.

        mux = (POS_INPUT << 4) | NEG_INPUT
        # STATUS=0x00: MSB-first, input buffer OFF, auto-calibration OFF.
        # ON/OFF hardware comparison: buffer OFF restores the ~61 mV shunt reading.
        # A small differential voltage does not imply low input common-mode voltage.
        # ADCON=0x00: PGA=1, sensor detect currents OFF, clock output OFF.
        # DRATE=0x82: 100 SPS with a 7.68 MHz clock.
        self.wait_ready()
        self.cs.value(0)
        try:
            time.sleep_us(2)
            self.spi.write(bytes([0x50, 0x03, 0x00, mux, 0x00, 0x82]))
            time.sleep_us(10)
        finally:
            self.cs.value(1)
        self.command(0xF0)  # SELFCAL after final configuration.
        time.sleep_ms(2)
        self.wait_ready(2000)
        regs = self.read_registers(0, 4)
        if ((regs[0] & 0x0E) != 0x00 or regs[1] != mux
                or regs[2] != 0x00 or regs[3] != 0x82):
            raise OSError('ADC register verification failed: ' + str(list(regs)))
        self.command(0xFC)  # SYNC
        self.command(0x00)  # WAKEUP; restart conversion/filter.
        self.wait_ready()
        return list(regs)

    def read_raw(self):
        self.wait_ready()
        self.cs.value(0)
        try:
            time.sleep_us(2)
            self.spi.write(b'\x01')  # RDATA
            time.sleep_us(10)
            data = self.spi.read(3, 0xFF)
        finally:
            self.cs.value(1)
            time.sleep_us(10)
        raw = (data[0] << 16) | (data[1] << 8) | data[2]
        if raw & 0x800000:
            raw -= 0x1000000
        if raw in (-8388608, 8388607):
            raise ValueError('ADC saturated: check input range, reference and wiring')
        return raw

    def close(self):
        self.cs.value(1)
        self.spi.deinit()


# REQUIRED: measured shunt resistance in ohms, NOT heater resistance.
# Example ONLY: for a verified 0.1-ohm shunt, set SHUNT_OHMS = 0.1.
SHUNT_OHMS = 0.1
SHUNT_ZERO_V = 0.0
SHUNT_CAL_GAIN = 1.0
# Existing divider 4k/1k -> DIVIDER_RATIO=5.0 above.
# If physically changed to 5k/1k, change DIVIDER_RATIO to 6.0.
PAIRS_PER_FRAME = 4
# Diagnostic thresholds; tune from real noise and relay-switching tests.
VOLTAGE_CHANGE_LIMIT_V = 0.10  # Source-referred change within V-I-V sequence.
CURRENT_CHANGE_LIMIT_A = 0.10 # Frame variation; applies only with configured Rs.
ADC_MARGIN_LIMIT_V = 4.75    # 5 V AVDD, 2.5 V reference, buffer OFF, PGA=1.
# Check each input common-mode range separately from this differential threshold.


def read_channel(adc, positive, negative):
    adc.wait_ready()
    adc.cs.value(0)
    try:
        time.sleep_us(10)
        adc.spi.write(bytes([0x51, 0x00, (positive << 4) | negative]))
        time.sleep_us(20)
    finally:
        adc.cs.value(1)
    # Restart filter after MUX change and wait for a fully settled conversion.
    adc.command(0xFC)  # SYNC
    adc.command(0x00)  # WAKEUP
    raw = adc.read_raw()
    return raw * (2.0 * VREF_VOLTS / PGA) / 8388607.0


def calculate(source_v, shunt_v, resistance):
    heater_v = source_v - shunt_v
    if resistance is None:
        return heater_v, None, None
    current_a = shunt_v / resistance
    return heater_v, current_a, heater_v * current_a


class TempProbe:
    CONV_MS = 800                     # 12-bit conversion 750 ms + margin

    def __init__(self, pin):
        self.ds = ds18x20.DS18X20(onewire.OneWire(Pin(pin)))
        self.rom = None
        self.value = None
        self.value_ms = 0
        self.sample_seq = 0
        self.conv_ms = None
        self.scan_ms = None
        self.fails = 0

    def _configure(self):
        buf = self.ds.read_scratch(self.rom)
        if (buf[4] & 0x60) != (TEMP_CONFIG & 0x60):
            self.ds.write_scratch(self.rom, bytes([buf[2], buf[3], TEMP_CONFIG]))
            time.sleep_ms(20)
            buf = self.ds.read_scratch(self.rom)
        if (buf[4] & 0x60) != (TEMP_CONFIG & 0x60):
            raise ValueError('resolution config failed: 0x%02x' % buf[4])

    def _scan(self):
        try:
            roms = self.ds.scan()
        except Exception:
            roms = []
        self.rom = roms[0] if roms else None
        self.conv_ms = None
        self.value = None
        if self.rom is not None:
            try:
                self._configure()
            except Exception as e:
                _log("WARN", "DS18B20 config failed: %r" % e)
                self.rom = None
        return self.rom

    def _read(self):
        """Read the previous conversion. Bad scratchpad / 85 C power-on / out of range -> raise."""
        rom = self.rom
        if rom[0] in (0x28, 0x22):
            buf = self.ds.read_scratch(rom)
            if buf[4] & 0x9F != 0x1F:
                raise ValueError("scratchpad abnormal %s" % _hex(buf))
            raw = buf[0] | (buf[1] << 8)
            if raw & 0x8000:
                raw -= 0x10000
            if raw == 0x0550:
                raise ValueError("85 C power-on value (conversion not ready or reset)")
            t = raw / 16
        else:
            t = self.ds.read_temp(rom)
        if not TEMP_RANGE_C[0] <= t <= TEMP_RANGE_C[1]:
            raise ValueError("%.4f C outside plausible range" % t)
        return t

    def prime(self):
        """Blocking first read at startup so the first frame already has a value."""
        if self._scan() is None:
            return None
        try:
            self.ds.convert_temp()
            time.sleep_ms(self.CONV_MS)
            self.value = self._read()
            self.value_ms = time.ticks_ms()
            self.sample_seq += 1
        except Exception as e:
            _log("WARN", "DS18B20 first read failed: %r" % e)
            return None
        return self.value

    def poll(self, now):
        """Call once per idle gap: read the result when due and start the next conversion."""
        if self.rom is None:
            if self.scan_ms is not None and time.ticks_diff(now, self.scan_ms) < 5000:
                return
            self.scan_ms = now
            if self._scan() is None:
                return
            _log("INFO", "DS18B20 found: rom=%s" % _hex(self.rom))
        try:
            if self.conv_ms is not None:
                if time.ticks_diff(now, self.conv_ms) < self.CONV_MS:
                    return
                self.value = self._read()
                self.value_ms = time.ticks_ms()
                self.sample_seq += 1
                self.fails = 0
            self.ds.convert_temp()
            self.conv_ms = now
        except Exception as e:
            self.conv_ms = None
            self.fails += 1
            if self.fails >= 3:
                _log("WARN", "DS18B20 read failed %d times (%r), rescanning bus" % (self.fails, e))
                self.rom = None
                self.scan_ms = None
                self.fails = 0

    def current(self, now):
        if self.value is None or time.ticks_diff(now, self.value_ms) > TEMP_MAX_AGE_MS:
            return None
        return self.value

class EnergyAccumulator:
    """Trapezoidal integration between valid frame midpoint estimates."""
    def __init__(self):
        self.energy_j = 0.0
        self.integrated_time_s = 0.0
        self.missing_time_s = 0.0
        self.last_ticks = None
        self.last_power_w = None

    def snapshot(self):
        return {'energy_j': self.energy_j,
                'energy_wh': self.energy_j / 3600.0,
                'integrated_time_s': self.integrated_time_s,
                'missing_time_s': self.missing_time_s}

    def update(self, sample_ticks, power_w, valid):
        power = power_w if valid and power_w is not None else None
        integrated = False
        if self.last_ticks is not None:
            dt_s = time.ticks_diff(sample_ticks, self.last_ticks) / 1000.0
            if dt_s > 0:
                if self.last_power_w is not None and power is not None:
                    self.energy_j += (self.last_power_w + power) * 0.5 * dt_s
                    self.integrated_time_s += dt_s
                    integrated = True
                else:
                    # Do not bridge an invalid frame with an assumed power.
                    self.missing_time_s += dt_s
        self.last_ticks = sample_ticks
        self.last_power_w = power
        result = self.snapshot()
        result['energy_integrated_this_frame'] = integrated
        return result


def main():
    if SHUNT_OHMS is not None and SHUNT_OHMS <= 0:
        raise ValueError('SHUNT_OHMS must be positive or None')
    print('# Heater monitor: voltage AIN7-AINCOM; current AIN4-AIN5')
    print('# Temperature: DS18B20 DQ=GPIO4 (4.7k pull-up), about 1 Hz')
    print('# AIN4=heater negative/shunt top; AIN5=shunt bottom/power negative')
    print('# Divider bottom and AINCOM connect to shunt bottom, NOT top.')
    print('# No relay control. Sequential measurements, not simultaneous.')
    if SHUNT_OHMS is None:
        print('# Set SHUNT_OHMS to measured ohms to enable current and power.')
    energy = EnergyAccumulator()
    adc = ADS1256()
    try:
        regs = adc.configure()
        temp = TempProbe(TEMP_PIN)
        t0 = temp.prime()
        if t0 is None:
            temp.scan_ms = time.ticks_ms()
            print('# WARN DS18B20 not ready: temperature_c=null, rescan every 5 s; '
                  'check DQ->GPIO4, 4.7k pull-up to 3V3, VCC/GND')
        else:
            print('# INFO DS18B20 ready: rom=%s T=%.4f C' % (_hex(temp.rom), t0))
        print(json.dumps({'event': 'ready', 'registers': regs,
                          'buffer_on': False,
                          'energy_method': 'trapezoid_frame_midpoints',
                          'wire_loss_corrected': False,
                          'divider_ratio': DIVIDER_RATIO,
                          'temperature_pin': TEMP_PIN,
                          'temperature_present': temp.rom is not None,
                          'temperature_resolution_bits': TEMP_RESOLUTION_BITS,
                          'shunt_ohms': SHUNT_OHMS, 'calibrated': False}))
        seq = 0
        while True:
            started = time.ticks_ms()
            sources, shunts, heaters, currents, powers = [], [], [], [], []
            flags = []
            if SHUNT_OHMS is None:
                flags.append('SHUNT_NOT_CONFIGURED')
            max_voltage_change = 0.0
            for _ in range(PAIRS_PER_FRAME):
                # Bracket current reading with voltage readings to detect some
                # switching events. This cannot detect all asynchronous edges.
                v_before = read_channel(adc, 7, 8)
                temp.poll(time.ticks_ms())
                v_shunt_raw = read_channel(adc, 4, 5)
                temp.poll(time.ticks_ms())
                v_after = read_channel(adc, 7, 8)
                temp.poll(time.ticks_ms())
                change = abs(v_after - v_before) * CAL_GAIN * DIVIDER_RATIO
                max_voltage_change = max(max_voltage_change, change)
                if change > VOLTAGE_CHANGE_LIMIT_V:
                    flags.append('VOLTAGE_CHANGED_DURING_PAIR')
                if max(v_before, v_after, v_shunt_raw) >= ADC_MARGIN_LIMIT_V:
                    flags.append('ADC_INPUT_NEAR_LIMIT')
                # This test cannot detect unsafe common-mode voltages on AIN4/5.
                source = (((v_before + v_after) / 2.0) - ZERO_OFFSET_V) * CAL_GAIN * DIVIDER_RATIO
                shunt = (v_shunt_raw - SHUNT_ZERO_V) * SHUNT_CAL_GAIN
                heater, current, power = calculate(source, shunt, SHUNT_OHMS)
                sources.append(source)
                shunts.append(shunt)
                heaters.append(heater)
                if shunt < -0.001 or heater < -0.05:
                    flags.append('CHECK_POLARITY_OR_ZERO')
                if current is not None:
                    currents.append(current)
                    powers.append(power)
            if currents and max(currents) - min(currents) > CURRENT_CHANGE_LIMIT_A:
                flags.append('CURRENT_CHANGED_DURING_FRAME')
            flags = sorted(set(flags))
            n = float(PAIRS_PER_FRAME)
            current_mean = sum(currents) / n if currents else None
            # Mean of pairwise powers, not product of separate frame averages.
            power_mean = sum(powers) / n if powers else None
            finished = time.ticks_ms()
            window_ms = time.ticks_diff(finished, started)
            sample_ticks = time.ticks_add(started, window_ms // 2)
            energy_fields = energy.update(sample_ticks, power_mean, not flags)
            temperature = temp.current(finished)
            temperature_age_ms = (None if temp.value is None else
                                  time.ticks_diff(finished, temp.value_ms))
            frame = {
                'seq': seq, 'ticks_ms': finished,
                'sample_ticks_ms': sample_ticks,
                'window_ms': window_ms,
                'pairs': PAIRS_PER_FRAME,
                'source_voltage_v': sum(sources) / n,
                'shunt_voltage_v': sum(shunts) / n,
                'heater_voltage_v': sum(heaters) / n,
                'current_a': current_mean,
                'current_squared_mean_a2': sum(i * i for i in currents) / n if currents else None,
                'power_w': power_mean if not flags else None,
                'quality_flags': flags,
                'valid': not flags,
                'max_pair_voltage_change_v': max_voltage_change,
                'temperature_c': temperature,
                'temperature_sensor_id': _hex(temp.rom) if temp.rom is not None else None,
                'temperature_sample_seq': temp.sample_seq,
                'temperature_sample_ticks_ms': temp.value_ms if temp.value is not None else None,
                'temperature_valid': temperature is not None,
                'temperature_age_ms': temperature_age_ms,
                'sensor_flags': [] if temperature is not None else ['TEMP_INVALID']
            }
            frame.update(energy_fields)
            print(json.dumps(frame))
            seq += 1
            idle_until = time.ticks_add(time.ticks_ms(), 50)
            while time.ticks_diff(idle_until, time.ticks_ms()) > 0:
                temp.poll(time.ticks_ms())
                time.sleep_ms(10)
    except KeyboardInterrupt:
        stopped = energy.snapshot()
        stopped.update({'event': 'stopped', 'note': 'heater relay was not controlled'})
        print(json.dumps(stopped))
    except Exception as exc:
        error = energy.snapshot()
        error.update({'event': 'error', 'valid': False, 'message': str(exc)})
        print(json.dumps(error))
        raise
    finally:
        adc.close()


if __name__ == '__main__':
    main()
