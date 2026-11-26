"""ST7796S SPI driver, 320x480 portrait, RGB666 (three bytes per pixel).
Initialization adapted from the display initialization shipped in the original
project. Panel wiring/specification: Waveshare 3.5inch Capacitive Touch LCD.
"""
import time
import numpy as np
import spidev
from gpiozero import DigitalOutputDevice, PWMOutputDevice

class ST7796:
    width, height = 320, 480

    def __init__(self, config):
        self.config = config
        self.GPIO_RST_PIN = DigitalOutputDevice(config.get('lcd_rst', 27), initial_value=True)
        self.GPIO_DC_PIN = DigitalOutputDevice(config.get('lcd_dc', 25), initial_value=True)
        self.GPIO_BL_PIN = PWMOutputDevice(config.get('lcd_bl', 18), frequency=1000)
        self.SPI = spidev.SpiDev(0, 0)
        self.SPI.max_speed_hz = config.get('spi_speed_hz', 32000000)
        self.SPI.mode = 0
        self.bl_DutyCycle(0)
        self.lcd_init()
        self.bl_DutyCycle(100)

    def bl_DutyCycle(self, duty):
        self.GPIO_BL_PIN.value = duty / 100

    def set_sleep(self, sleeping):
        if sleeping:
            self.bl_DutyCycle(0)
            self.command(0x28)  # Display off
            self.command(0x10)  # Sleep in
            time.sleep(0.12)
        else:
            self.command(0x11)  # Sleep out
            time.sleep(0.12)
            self.command(0x29)  # Display on
            self.bl_DutyCycle(100)

    def command(self, value):
        self.GPIO_DC_PIN.off()
        self.SPI.writebytes([value])

    def data(self, value):
        self.GPIO_DC_PIN.on()
        self.SPI.writebytes([value])

    def reset(self):
        self.GPIO_RST_PIN.on()
        time.sleep(.01)
        self.GPIO_RST_PIN.off()
        time.sleep(.02)
        self.GPIO_RST_PIN.on()
        time.sleep(.12)

    def lcd_init(self):
        self.reset()
        self.command(0x11)      
        time.sleep(0.12)

        self.command(0x36)      # Memory Data Access Control MY,MX~~
        self.data(self.config.get('lcd_madctl', 0x48))    

        self.command(0x3A)      
        self.data(0x66)    # self.data(0x66) 

        self.command(0xF0)      # Command Set Control
        self.data(0xC3)    

        self.command(0xF0)      
        self.data(0x96)    

        self.command(0xB4)      
        self.data(0x01)    

        self.command(0xB7)      
        self.data(0xC6)    

        self.command(0xC0)      
        self.data(0x80)    
        self.data(0x45)    

        self.command(0xC1)      
        self.data(0x13)    # 18  #00

        self.command(0xC2)      
        self.data(0xA7)    

        self.command(0xC5)      
        self.data(0x0A)    

        self.command(0xE8)      
        self.data(0x40) 
        self.data(0x8A) 
        self.data(0x00) 
        self.data(0x00) 
        self.data(0x29) 
        self.data(0x19) 
        self.data(0xA5) 
        self.data(0x33) 

        self.command(0xE0) 
        self.data(0xD0) 
        self.data(0x08) 
        self.data(0x0F) 
        self.data(0x06) 
        self.data(0x06) 
        self.data(0x33) 
        self.data(0x30) 
        self.data(0x33) 
        self.data(0x47) 
        self.data(0x17) 
        self.data(0x13) 
        self.data(0x13) 
        self.data(0x2B) 
        self.data(0x31) 

        self.command(0xE1) 
        self.data(0xD0) 
        self.data(0x0A) 
        self.data(0x11) 
        self.data(0x0B) 
        self.data(0x09) 
        self.data(0x07) 
        self.data(0x2F) 
        self.data(0x33) 
        self.data(0x47) 
        self.data(0x38) 
        self.data(0x15) 
        self.data(0x16) 
        self.data(0x2C) 
        self.data(0x32) 
    
        self.command(0xF0)      
        self.data(0x3C)    

        self.command(0xF0)      
        self.data(0x69)    
        
        
        self.command(0x21 if self.config.get('lcd_invert', True) else 0x20)

        self.command(0x11)

        time.sleep(0.1)

        self.command(0x29)
        
    def set_windows(self, x0, y0, x1, y1):
        for command, start, end in ((0x2A, x0, x1), (0x2B, y0, y1)):
            self.command(command)
            for value in (start >> 8, start & 255, end >> 8, end & 255):
                self.data(value)
        self.command(0x2C)

    def show_image(self, image):
        if image.size != (self.width, self.height):
            raise ValueError('Image must be 320x480 pixels')
        pixels = (np.asarray(image.convert('RGB'), dtype=np.uint8) & 0xFC).tobytes()
        self.set_windows(0, 0, self.width - 1, self.height - 1)
        self.GPIO_DC_PIN.on()
        for offset in range(0, len(pixels), 4096):
            self.SPI.writebytes(list(pixels[offset:offset + 4096]))
