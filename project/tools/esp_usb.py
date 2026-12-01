"""Select the single attached Espressif USB device without relying on its port name."""

from serial.tools import list_ports


def select_port(parser, requested=None):
    if requested:
        return requested
    connected = list(list_ports.comports())
    ports = [x.device for x in connected if x.vid == 0x303A]
    if len(ports) > 1:
        parser.error(
            "Подключено несколько USB-устройств Espressif: "
            + ", ".join(ports)
            + ". Выберите нужное с помощью --port <порт>."
        )
    if not ports:
        usb_ports = [x for x in connected if x.vid is not None]
        details = ""
        if usb_ports:
            details = " Видимые USB-порты: " + "; ".join(
                f"{x.device} ({x.description}, VID:PID={x.vid:04X}:{x.pid or 0:04X})"
                for x in usb_ports
            ) + "."
        parser.error(
            "Прямой USB ESP32 не найден."
            + details
            + " Подключите ESP32-S3 через разъём USB/OTG кабелем с передачей данных."
            " Разъём UART/COM не выдаёт карточку подготовки в текущей прошивке."
            " Для ручного выбора доступен --port <порт>."
        )
    return ports[0]
