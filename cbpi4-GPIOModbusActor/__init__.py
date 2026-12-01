import asyncio
import builtins
import json
import logging
import os
import threading
import time
from unittest.mock import MagicMock, patch
from cbpi.api import CBPiActor, Property, parameters, action

logger = logging.getLogger(__name__)

# БЕЗОПАСНАЯ ЗАГЛУШКА ДЛЯ WINDOWS
try:
    import RPi.GPIO as GPIO
except Exception:
    logger.warning("Failed to load RPi.GPIO. Using Mock instead (Windows test mode)")
    MockRPi = MagicMock()
    modules = {"RPi": MockRPi, "RPi.GPIO": MockRPi.GPIO}
    patcher = patch.dict("sys.modules", modules)
    patcher.start()
    import RPi.GPIO as GPIO

GPIO.setwarnings(False)

if GPIO.getmode() is None:
    GPIO.setmode(GPIO.BCM)

try:
    from pymodbus.client import ModbusSerialClient
except ImportError:
    logger.error("pymodbus not installed. Run: pipx runpip cbpi4 install pymodbus pyserial")
    ModbusSerialClient = None


POWER_FILE_NAME = "gpiomodbusactor_power.json"
FIRST_START_POWER = 0   # мощность при самом первом запуске, %

TIMEOUT = 0.5        # секунд ожидания ответа
RETRIES = 0          # повторы запроса отключены
RETRY_PAUSE = 5.0    # пауза между попытками периодической записи при потере связи
REFRESH_SEC = 2      # период повторной записи нужного значения

# Общий реестр клиентов для ModbusActor и GPIOModbusActor
_buses = builtins.__dict__.setdefault("_zz_modbus_buses", {})


class _Bus:
    """Один клиент на serial-порт, все записи по очереди."""

    def __init__(self, port, baudrate):
        self.port = port
        self.baudrate = baudrate
        self.lock = threading.Lock()
        self.client = None
        self.users = 0
        self.retry_after = 0.0
        self.online = None

    def _open(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = ModbusSerialClient(
            port=self.port, baudrate=self.baudrate, bytesize=8,
            parity='N', stopbits=1, timeout=TIMEOUT, retries=RETRIES
        )
        if not self.client.connect():
            raise ConnectionError(f"cannot open {self.port}")

    def write(self, slave_id, register, value_fn, force):
        """Синхронная запись, вызывается в потоке. value_fn вычисляется под блокировкой."""
        with self.lock:
            if not force and time.monotonic() < self.retry_after:
                return False
            value = value_fn()
            try:
                if self.client is None or not self.client.connected:
                    self._open()
                resp = self.client.write_register(register, value, device_id=slave_id)
                if resp is None or resp.isError():
                    raise IOError(f"bad response: {resp}")
            except Exception as e:
                self.retry_after = time.monotonic() + RETRY_PAUSE
                if self.online is not False:
                    logger.warning(f"Modbus {self.port}: no link ({e}). Normal if hardware is unplugged")
                self.online = False
                return False
            if self.online is False:
                logger.warning(f"Modbus {self.port}: link restored")
            self.online = True
            return True

    def close(self):
        with self.lock:
            if self.client is not None:
                try:
                    self.client.close()
                except Exception:
                    pass
                self.client = None


def _get_bus(port, baudrate):
    bus = _buses.get(port)
    if bus is None:
        bus = _Bus(port, baudrate)
        _buses[port] = bus
    elif bus.baudrate != baudrate:
        logger.warning(f"Modbus {port}: different baudrate {baudrate} ignored, using {bus.baudrate}")
    bus.users += 1
    return bus


def _release_bus(bus):
    bus.users -= 1
    if bus.users <= 0:
        bus.close()
        if _buses.get(bus.port) is bus:
            del _buses[bus.port]


def _clamp_power(value):
    """Приводит значение к целому числу 0..100."""
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        return FIRST_START_POWER
    return max(0, min(100, value))


@parameters([
    Property.Select(
        label="GPIO",
        options=[str(i) for i in range(2, 28)],
        description="GPIO pin (BCM) for the Run/Stop relay (Direct dry contact)"
    ),
    Property.Text(label="Serial Port", configurable=True, default_value="/dev/ttyUSB0", description="Serial port (e.g., /dev/ttyUSB0)"),
    Property.Number(label="Baudrate", configurable=True, default_value=4800, description="Baudrate (4800, 9600, 19200, etc.)"),
    Property.Number(label="Slave ID", configurable=True, default_value=1, description="Modbus Slave ID (1-254)"),
    Property.Number(label="Register Address", configurable=True, default_value=0, description="Register address for 0-10V output"),
    Property.Number(label="Max Value", configurable=True, default_value=4095, description="Max value for 100% power (e.g., 4095)")
])
class GPIOModbusActor(CBPiActor):

    def __init__(self, cbpi, id, props):
        super(GPIOModbusActor, self).__init__(cbpi, id, props)
        self.bus = None
        self.power = 0
        self.state = False
        self._starting = False
        self._dirty = asyncio.Event()
        self.gpio = None
        self.serial_port = None
        self.baudrate = 4800
        self.slave_id = 1
        self.register = 0
        self.max_value = 4095

    # ----- сохранение / загрузка мощности -----------------------------------
    def _power_file(self):
        cf = getattr(self.cbpi, "config_folder", None)
        try:
            return cf.get_file_path(POWER_FILE_NAME)
        except Exception:
            return os.path.join("./config", POWER_FILE_NAME)

    def _load_saved_power(self):
        try:
            with open(self._power_file(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if str(self.id) in data:
                return _clamp_power(data[str(self.id)])
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"GPIOModbusActor {self.id}: cannot read saved power: {e}")
        return FIRST_START_POWER

    def _save_power(self):
        path = self._power_file()
        try:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
            data[str(self.id)] = self.power
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"GPIOModbusActor {self.id}: cannot save power: {e}")

    # ----- Modbus -----------------------------------------------------------
    def _current_value(self):
        output_power = self.power if (self.state or self._starting) else 0
        return int((output_power / 100.0) * self.max_value)

    async def _apply_output(self, force=True):
        if self.bus is None:
            return False
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self.bus.write, self.slave_id, self.register, self._current_value, force
        )

    async def on_start(self):
        self.power = self._load_saved_power()
        try:
            await self.cbpi.actor.actor_update(self.id, self.power)
        except Exception:
            pass
        try:
            self.gpio = int(self.props.get("GPIO", 17))
            GPIO.setup(self.gpio, GPIO.OUT)
            GPIO.output(self.gpio, GPIO.LOW)

            self.serial_port = self.props.get("Serial Port", "/dev/ttyUSB0")
            self.baudrate = int(self.props.get("Baudrate", 4800))
            self.slave_id = int(self.props.get("Slave ID", 1))
            self.register = int(self.props.get("Register Address", 0))
            self.max_value = int(self.props.get("Max Value", 4095))

            if ModbusSerialClient is None:
                logger.error("Cannot initialize Modbus: pymodbus library is missing")
                return

            self.bus = _get_bus(self.serial_port, self.baudrate)
            logger.info(f"GPIOModbusActor {self.id}: port {self.serial_port}, slave {self.slave_id}, register {self.register}")
            self._dirty.set()
        except Exception as e:
            logger.error(f"Error initializing GPIOModbusActor {self.id}: {e}")

    async def on(self, power=None, output=None):
        """ВКЛЮЧЕНИЕ: пишем сохранённую мощность, реле замыкаем только после успешной записи (Fail-Safe)."""
        self.power = _clamp_power(self.power)
        self._starting = True
        try:
            success = await self._apply_output(force=True)
        finally:
            self._starting = False

        if success:
            GPIO.output(self.gpio, GPIO.HIGH)
            logger.info(f"GPIOModbusActor {self.id} ON - GPIO {self.gpio} (HIGH) - Power {self.power}%")
            self.state = True
            await self.cbpi.actor.actor_update(self.id, self.power)
            self._dirty.set()
        else:
            logger.warning(f"GPIOModbusActor {self.id}: Modbus write FAILED. GPIO NOT closed for safety!")

    async def off(self):
        """ВЫКЛЮЧЕНИЕ: реле размыкается сразу, 0 в регистр уходит в фоне."""
        logger.info(f"GPIOModbusActor {self.id} OFF - GPIO {self.gpio} (LOW)")
        if self.gpio is not None:
            GPIO.output(self.gpio, GPIO.LOW)
        self.state = False
        await self.cbpi.actor.actor_update(self.id, self.power)
        self._dirty.set()

    async def set_power(self, power):
        """Обновление мощности без изменения ВКЛ/ВЫКЛ. Запись в Modbus идёт в фоне."""
        self.power = _clamp_power(power)
        self._save_power()
        await self.cbpi.actor.actor_update(self.id, self.power)
        if self.state:
            self._dirty.set()

    @action(key="Set Power", parameters=[Property.Number(label="Power", configurable=True, description="Power Setting [0-100]")])
    async def setpower(self, Power=0, **kwargs):
        await self.set_power(Power)

    def get_state(self):
        return self.state

    async def run(self):
        while self.running:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=REFRESH_SEC)
                self._dirty.clear()
                force = True
            except asyncio.TimeoutError:
                force = False
            try:
                await self._apply_output(force=force)
            except Exception as e:
                logger.warning(f"GPIOModbusActor {self.id}: write error: {e}")

    async def on_stop(self):
        logger.info(f"GPIOModbusActor {self.id} on_stop triggered")
        if self.gpio is not None:
            GPIO.output(self.gpio, GPIO.LOW)
        self.state = False
        self._starting = False

        if self.bus is not None:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.bus.write, self.slave_id, self.register, (lambda: 0), True)
                logger.info(f"GPIOModbusActor {self.id}: Modbus forced to 0 on stop")
            except Exception as e:
                logger.warning(f"Failed to write 0 on stop: {e}")
            _release_bus(self.bus)
            self.bus = None


def setup(cbpi):
    cbpi.plugin.register("GPIOModbusActor", GPIOModbusActor)
    logger.info("GPIOModbusActor plugin loaded")
