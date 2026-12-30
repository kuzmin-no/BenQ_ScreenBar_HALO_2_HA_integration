import sys
import time
import config
import benq_halo.utils
from machine import Pin, SPI

try:
    from halo2_address import HALO2_ADDRESS
except ImportError:
    HALO2_ADDRESS = [0x01, 0x55, 0x0F, 0x0A]

# --- LR2021 Opcodes (from Semtech LR20xx Datasheet Rev 2.2) ---
CMD_READ_RX_FIFO         = [0x00, 0x01] # ReadRadioRxFifo
CMD_WRITE_TX_FIFO        = [0x00, 0x02] # WriteRadioTxFifo
CMD_GET_STATUS           = [0x01, 0x00] # GetStatus
CMD_GET_VERSION          = [0x01, 0x01] # GetVersion
CMD_GET_ERRORS           = [0x01, 0x10] # GetErrors
CMD_CLEAR_ERRORS         = [0x01, 0x11] # ClearErrors
CMD_SET_DIO_FUNCTION     = [0x01, 0x12] # SetDioFunction
CMD_SET_DIO_IRQ_CONFIG   = [0x01, 0x15] # SetDioIrqConfig
CMD_CLEAR_IRQ            = [0x01, 0x16] # ClearIrq
CMD_GET_AND_CLEAR_IRQ    = [0x01, 0x17] # GetAndClearIrqStatus
CMD_CLEAR_RX_FIFO        = [0x01, 0x1E] # ClearRxFifo
CMD_CLEAR_TX_FIFO        = [0x01, 0x1F] # ClearTxFifo
CMD_CALIBRATE            = [0x01, 0x22] # Calibrate
CMD_CALIBRATE_FE         = [0x01, 0x23] # CalibFE
CMD_SET_STANDBY          = [0x01, 0x28] # SetStandby
CMD_SET_RF_FREQUENCY     = [0x02, 0x00] # SetRfFrequency
CMD_SET_RX_PATH          = [0x02, 0x01] # SetRxPath
CMD_SET_PA_CONFIG        = [0x02, 0x02] # SetPaConfig
CMD_SET_TX_PARAMS        = [0x02, 0x03] # SetTxParams
CMD_SET_RX_TX_FALLBACK   = [0x02, 0x06] # SetRxTxFallbackMode
CMD_SET_PKT_TYPE         = [0x02, 0x07] # SetPacketType
CMD_SET_RX               = [0x02, 0x0C] # SetRx
CMD_SET_TX               = [0x02, 0x0D] # SetTx
CMD_GET_RX_PKT_LENGTH    = [0x02, 0x12] # GetRxPktLength
CMD_SET_FSK_MOD_PARAMS   = [0x02, 0x40] # SetFskModulationParams
CMD_SET_FSK_PKT_PARAMS   = [0x02, 0x41] # SetFskPacketParams
CMD_SET_FSK_SYNC_WORD    = [0x02, 0x44] # SetFskSyncword

RF_FREQUENCY  = 2405000000 # Channel 1 = 2405 MHz (default)
BITRATE       = 125000     # 125 Kbps
DEVIATION     = 160000     # Frequency deviation in Hz
PULSE_BT_05   = 0x05       # Gaussian filter BT 0.5
RX_BW_476     = 81         # 476.2 kHz (LR1121 driver uses 467 kHz)
RX_BOOST_HF   = 0x04       # Recommended value for the 2.4 GHz path
TX_POWER      = 0          # In 0.5 dB steps: 0 = 0 dBm, max 24 = 12 dBm
RAMP_8_US     = 0x02       # Short ramp for the fast TX -> RX switch

STANDBY_RC    = 0x00
STANDBY_XOSC  = 0x01
FALLBACK_FS   = 0x03
PKT_TYPE_FSK  = 0x02
IRQ_SYNC_WORD = 1 << 6
IRQ_RX_DONE   = 1 << 18
IRQ_TX_DONE   = 1 << 19
IRQ_TIMEOUT   = 1 << 21
IRQ_DIO       = 11         # LR2021 DIO connected to dio11_pin
ACK_RX_WINDOW = 328        # 10 ms in 1/32768 s steps

BUF_SIZE_1p = 14
BUF_SIZE_2p = 36

# The LSBs of the 64-bit field are used as sync word. The last byte: 0x80 = MSB first + length in bits.
# Use whole bytes only: 33 bits didn't work with the lamp, but 32 bits did.
SYNC_WORD = [0x00, 0x00, 0x00, 0x00] + HALO2_ADDRESS[::-1] + [0x80 | 32]

class lr2021:
    def __init__(self, spi_num = getattr(config, 'SPI_NUM', None),
                       cs_pin = getattr(config, 'CS_PIN', None),
                       sck_pin = getattr(config, 'SCK_PIN', None), 
                       mosi_pin = getattr(config, 'MOSI_PIN', None), 
                       miso_pin = getattr(config, 'MISO_PIN', None),
                       rst_pin = getattr(config, 'RST_PIN', None),
                       busy_pin = getattr(config, 'BUSY_PIN', None),
                       dio11_pin = getattr(config, 'DIO11_PIN', None),
                       baudrate = 4000000,
                       debug = getattr(config, 'DEBUG', None)):

        self._debug = False if debug is None else debug
        self.sniffer_fifo = []
        self.pkt_len = BUF_SIZE_2p
        self.pid = benq_halo.utils.create_cycling_pid()
        platform = sys.platform

        # Default pin configuration
        if platform == "esp32":
            spi_num = 1 if spi_num is None else spi_num
            cs_pin = 5 if cs_pin is None else cs_pin
            sck_pin = 18 if sck_pin is None else sck_pin
            mosi_pin = 23 if mosi_pin is None else mosi_pin
            miso_pin = 19 if miso_pin is None else miso_pin
            rst_pin = 16 if rst_pin is None else rst_pin
            busy_pin = 17 if busy_pin is None else busy_pin
            dio11_pin = 4 if dio11_pin is None else dio11_pin
            
        elif platform == "rp2":
            spi_num= 0 if spi_num is None else spi_num
            cs_pin = 1 if cs_pin is None else cs_pin
            sck_pin = 2 if sck_pin is None else sck_pin
            mosi_pin = 3 if mosi_pin is None else mosi_pin
            miso_pin = 4 if miso_pin is None else miso_pin
            rst_pin = 5 if rst_pin is None else rst_pin
            busy_pin = 6 if busy_pin is None else busy_pin
            dio11_pin = 7 if dio11_pin is None else dio11_pin

        else:
            raise RuntimeError(f"Unsupported platform: {platform}")

        # Init GPIO
        self._spi_num = spi_num
        self.cs = Pin(cs_pin, Pin.OUT, value=1)
        self._sck = Pin(sck_pin, Pin.OUT)
        self._mosi = Pin(mosi_pin, Pin.OUT)
        self._miso = Pin(miso_pin, Pin.IN)
        self.busy = Pin(busy_pin, Pin.IN, Pin.PULL_UP)
        self.rst = Pin(rst_pin, Pin.OUT, value=1)
        self.dio11 = Pin(dio11_pin, Pin.IN)

        # Init SPI. If the program is started again without a hardware reset, ESP32 can keep SPI from the previous run and ignore
        # init with the same settings, although the pins above are already disconnected from it. So init SPI with another
        # baudrate first to force the complete init.
        SPI(self._spi_num, baudrate=baudrate // 2, polarity=0, phase=0, sck=self._sck, mosi=self._mosi, miso=self._miso)
        self.spi = SPI(self._spi_num, baudrate=baudrate, polarity=0, phase=0, sck=self._sck, mosi=self._mosi, miso=self._miso)

        self.reset()

        self.check_version()

        # Core2021 has a crystal, so SetTcxoMode must not be used
        self.config_cmd(CMD_SET_STANDBY, [STANDBY_RC])
        self.config_cmd(CMD_CLEAR_ERRORS)

        # The packet type must be selected before other radio settings
        self.config_cmd(CMD_SET_PKT_TYPE, [PKT_TYPE_FSK])
        self.config_cmd(CMD_SET_RX_PATH, [0x01, RX_BOOST_HF]) # 0x01 = HF path (2.4 GHz)
        self.config_cmd(CMD_SET_RF_FREQUENCY, RF_FREQUENCY.to_bytes(4, 'big'))

        # Calibrate all blocks, then the RX front end: frequency in 4 MHz steps, MSB = HF path
        self.config_cmd(CMD_CALIBRATE, [0x6F])
        self.config_cmd(CMD_CALIBRATE_FE, (0x8000 | (RF_FREQUENCY // 4000000)).to_bytes(2, 'big'))

        self.config_cmd(CMD_SET_FSK_MOD_PARAMS, list(BITRATE.to_bytes(4, 'big')) + [PULSE_BT_05, RX_BW_476] + list(DEVIATION.to_bytes(3, 'big')))
        self.set_packet_params(self.pkt_len)

        self.config_cmd(CMD_SET_FSK_SYNC_WORD, SYNC_WORD)

        self.config_cmd(CMD_SET_PA_CONFIG, [0x80, 0x67, 0x10]) # HF PA, LF PA settings (not in use), HF PA duty cycle 16
        self.config_cmd(CMD_SET_TX_PARAMS, [TX_POWER & 0xFF, RAMP_8_US])
        self.config_cmd(CMD_SET_RX_TX_FALLBACK, [FALLBACK_FS]) # Keep PLL running for the fast TX -> RX switch

        # DIO11 goes high when a packet is received or sent
        self.config_cmd(CMD_SET_DIO_FUNCTION, [IRQ_DIO, 0x10]) # 0x10 = IRQ, no pull-up/down
        self.config_cmd(CMD_SET_DIO_IRQ_CONFIG, [IRQ_DIO] + list((IRQ_RX_DONE | IRQ_TX_DONE).to_bytes(4, 'big')))

        self.check_errors()
        self.listen()

        print("Init complete.")

    def set_packet_params(self, packet_len):
        pkt_params = [
            0x00, 0x08,  # Preamble Length in bits (1 Byte = 8 bits)
            0x00,        # Preamble Detector Length (0x00 = Disabled, since the preamble is only 1 byte)
            0x00,        # Payload Length in bytes, no Address Filtering, Fixed-length packet
            0x00,        # Payload Length (high byte)
            packet_len,  # Payload Length (low byte)
            0x00         # CRC (bits 7:4) and Whitening (bits 3:0) are disabled
        ]
        self.write_cmd(CMD_SET_FSK_PKT_PARAMS, pkt_params)
        self.pkt_len = packet_len

    def wait_busy(self, timeout_ms=1000):
        start_time = time.ticks_ms()
        while self.busy.value() == 1:
            if time.ticks_diff(time.ticks_ms(), start_time) > timeout_ms:
                raise RuntimeError("LR2021 is busy or not connected, check BUSY, RESET and power pins!")
            time.sleep_us(10)

    def write_cmd(self, opcode, params=None):
        self.wait_busy()
        self.cs.value(0)
        self.spi.write(bytearray(opcode))
        if params:
            self.spi.write(bytearray(params))
        self.cs.value(1)

    def config_cmd(self, opcode, params=None):
        """Sends a command and reports if the transceiver has rejected it."""
        self.write_cmd(opcode, params)
        self.wait_busy()
        # Status of the previous command is shifted out while the next opcode is being sent
        status = bytearray(2)
        self.cs.value(0)
        self.spi.write_readinto(bytearray(CMD_GET_STATUS), status)
        self.cs.value(1)
        cmd_status = (status[0] >> 1) & 0x07 # 0 = FAIL, 1 = PERR, 2 = OK, 3 = DAT
        if cmd_status < 2:
            print("LR2021 command {:02X}{:02X} rejected: {}".format(opcode[0], opcode[1], "parameter error" if cmd_status else "failed"))

    def read_cmd(self, opcode, num_bytes):
        """Sends a command and reads the response in the next SPI frame. The first two bytes are the chip status."""
        self.write_cmd(opcode)
        self.wait_busy()
        self.cs.value(0)
        data = self.spi.read(num_bytes + 2)
        self.cs.value(1)
        return data[2:]

    def read_fifo(self, num_bytes):
        """Reads RX FIFO. Data follows the opcode in the same SPI frame."""
        self.wait_busy()
        self.cs.value(0)
        self.spi.write(bytearray(CMD_READ_RX_FIFO))
        data = self.spi.read(num_bytes)
        self.cs.value(1)
        return data

    def reset(self):
        self.rst.value(0)
        time.sleep_ms(20)
        self.rst.value(1)
        time.sleep_ms(50)
        self.wait_busy()

    def check_version(self):
        (fw_major, fw_minor) = self.read_cmd(CMD_GET_VERSION, 2)
        if (fw_major, fw_minor) in ((0x00, 0x00), (0xFF, 0xFF)):
            raise RuntimeError("Transceiver LR2021 not found! Response: {:02X} {:02X}".format(fw_major, fw_minor))
        print("LR2021 firmware version: {:02X}.{:02X}".format(fw_major, fw_minor)) # 01.18 is expected

    def check_errors(self):
        error_names = ["HF_XOSC_START", "LF_XOSC_START", "PLL_LOCK", "LF_RC_CALIB", "HF_RC_CALIB", "PLL_CALIB", "AAF_CALIB",
                       "IMG_CALIB", "CHIP_BUSY", "RXFREQ_NO_FE_CAL", "MEAS_UNIT_ADC_CALIB", "PA_OFFSET_CALIB"]
        errors = int.from_bytes(self.read_cmd(CMD_GET_ERRORS, 2), 'big')
        for bit, name in enumerate(error_names):
            if errors & (1 << bit):
                print(f"LR2021 error: {name}")

    def listen(self):
        """Switches the transceiver to RX mode with buffer for two packets."""
        self.write_cmd(CMD_SET_STANDBY, [STANDBY_XOSC])
        if self.pkt_len != BUF_SIZE_2p:
            self.set_packet_params(BUF_SIZE_2p)
        self.write_cmd(CMD_CLEAR_RX_FIFO)
        self.write_cmd(CMD_CLEAR_IRQ, [0xFF, 0xFF, 0xFF, 0xFF])
        self.write_cmd(CMD_SET_RX, [0x00, 0x00, 0x00]) # Single RX without timeout

    def start_sniffer_mode(self):
        self.listen()

    def sniffer_get_packet(self):
        if self.sniffer_fifo:
            return self.sniffer_fifo.pop()
        pkt_buffer = self.receive_raw_packet()
        if pkt_buffer:
            (packet1, packet2) = benq_halo.utils.parse_raw_packet(pkt_buffer, split=True)
            self.sniffer_fifo.append(packet2)
            return packet1
        else:
            return None

    def is_packet_valid(self, payload):
        return payload and payload["crc_valid"] and (payload["no_ack"] == 1)

    def receive_without_ack(self):
        pkt_buffer = self.receive_raw_packet()
        if pkt_buffer:
            if len(pkt_buffer) > BUF_SIZE_1p:
                (packet1, packet2) = benq_halo.utils.parse_raw_packet(pkt_buffer, split=True)
                if self.is_packet_valid(packet1):
                    return packet1
                elif self.is_packet_valid(packet2):
                    return packet2
        return None

    def find_address(self):
        return benq_halo.utils.extract_address(self.receive_raw_packet())

    def receive_packet(self):
        pkt_buffer = self.receive_raw_packet()
        if pkt_buffer:
            if len(pkt_buffer) > 14:
                (packet1, packet2) = benq_halo.utils.parse_raw_packet(pkt_buffer, split=True)
                if packet1 and packet1["crc_valid"] and (packet1["no_ack"] == 1):
                    return packet1["payload"]
                elif packet2 and packet2["crc_valid"] and (packet2["no_ack"] == 1):
                    return packet2["payload"]
            else:
                return benq_halo.utils.parse_raw_packet(pkt_buffer)["payload"]
        return None

    def receive_raw_packet(self):
        if self.dio11.value() != 1:
            return None

        data = None
        irq_status = int.from_bytes(self.read_cmd(CMD_GET_AND_CLEAR_IRQ, 4), 'big')
        if irq_status & IRQ_RX_DONE:
            pkt_len = int.from_bytes(self.read_cmd(CMD_GET_RX_PKT_LENGTH, 2), 'big')
            if pkt_len == self.pkt_len:
                data = self.read_fifo(pkt_len)
            elif self._debug:
                print(f"Unexpected packet length: {pkt_len}, expected: {self.pkt_len}")

        self.listen()
        return data

    def send_with_ack(self, payload):
        pkt_buffer = benq_halo.utils.compile_packet(next(self.pid), payload)
        self.write_cmd(CMD_SET_STANDBY, [STANDBY_XOSC])
        self.set_packet_params(BUF_SIZE_1p)
        self.write_cmd(CMD_CLEAR_RX_FIFO)
        self.write_cmd(CMD_CLEAR_TX_FIFO)
        self.write_cmd(CMD_CLEAR_IRQ, [0xFF, 0xFF, 0xFF, 0xFF])
        self.write_cmd(CMD_WRITE_TX_FIFO, pkt_buffer)
        switch_time = self.transmit_and_listen()
        if self._debug:
            benq_halo.utils.print_hex(pkt_buffer, "Sent")

        # Wait for ACK packet, it will be fetched by receive_packet()
        start_time = time.ticks_ms()
        while self.dio11.value() != 1:
            if time.ticks_diff(time.ticks_ms(), start_time) > 15:
                if self._debug:
                    irq_status = int.from_bytes(self.read_cmd(CMD_GET_AND_CLEAR_IRQ, 4), 'big')
                    print("No ACK. Switched to RX in {} us, receiver started: {}, lamp address detected: {}, IRQ: {:08X}".format(
                        switch_time, bool(irq_status & IRQ_TIMEOUT), bool(irq_status & IRQ_SYNC_WORD), irq_status))
                    self.check_errors()
                # No ACK, return to monitoring of the remote control
                self.listen()
                break
            time.sleep_us(10)

    @micropython.native
    def transmit_and_listen(self):
        """
        Sends the packet from TX FIFO and switches to RX as soon as possible to catch ACK. LR2021 rejects SetAutoRxTx, so it's
        done by the MCU. The lamp answers 184 us after the packet, and the last 7 unused bits of the buffer take 56 us of it.
        A short SPI write takes more than 100 us on ESP32, so SetRx is sent to the transceiver during TX, but it's executed only
        when CS goes high after TX is done.
        Returns time in us between TX done and RX start, or -1 if the packet is not sent.
        """
        set_tx = bytes(CMD_SET_TX + [0x00, 0x00, 0x00])
        set_rx = bytes(CMD_SET_RX + list(ACK_RX_WINDOW.to_bytes(3, 'big')))
        clear_tx_done = bytes(CMD_CLEAR_IRQ + list(IRQ_TX_DONE.to_bytes(4, 'big')))
        cs = self.cs
        dio = self.dio11
        write = self.spi.write
        ticks_us = time.ticks_us

        self.wait_busy()
        cs(0)
        write(set_tx)
        cs(1)
        self.wait_busy()
        cs(0)
        write(set_rx)

        # Delay-critical part: wait for TX done and execute SetRx
        count = 50000
        while not dio() and count:
            count -= 1
        tx_done = ticks_us()
        cs(1)
        rx_start = ticks_us()

        # Release DIO11, it will go high again when ACK is received
        self.wait_busy()
        cs(0)
        write(clear_tx_done)
        cs(1)
        self.wait_busy()
        return time.ticks_diff(rx_start, tx_done) if count else -1
