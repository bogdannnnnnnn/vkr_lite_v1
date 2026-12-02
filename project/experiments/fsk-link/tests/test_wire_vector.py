"""Compile the ESP's actual wire codec on a host; the expected bytes are literal."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class WireVector(unittest.TestCase):
    def test_device_codec(self):
        source = r'''
#include "wire.h"
#include <cassert>
#include <cstring>
int main() {
    // Independent wire vector, not packed with native struct endianness.
    const uint8_t expected[] = {0xf5,1,1,2,0x78,0x56,0x34,0x12,0x01,0x01,48,0};
    uint8_t packet[12+48] = {};
    wire::Header decoded = {};
    std::memcpy(packet, expected, sizeof(expected));
    assert(wire::decode(packet, sizeof(packet), decoded));
    assert(decoded.type == 1 && decoded.attempt == 2 && decoded.run == 0x12345678);
    assert(decoded.seq == 257 && decoded.length == 48);
    uint8_t encoded[12] = {};
    wire::encode(encoded, decoded);
    assert(!std::memcmp(encoded, expected, sizeof(expected)));
    assert(wire::synthetic(0x12345678,257,0) == 0x97);
    assert(wire::synthetic(0x12345678,257,1) == 0xa8);
    assert(!wire::decode(packet, sizeof(packet)-1, decoded));
    packet[2]=2;  // ACKs must not carry a vibration payload
    assert(!wire::decode(packet, sizeof(packet), decoded));
    packet[10]=0;
    assert(wire::decode(packet, 12, decoded));
    packet[3]=0;
    assert(!wire::decode(packet, 12, decoded));
}
'''
        include = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "wire-test"
            subprocess.run([os.environ.get("CXX", "c++"), "-std=c++11", "-Wall",
                            "-Wextra", "-Werror", "-I", str(include), "-x", "c++",
                            "-", "-o", str(exe)], input=source, text=True, check=True)
            subprocess.run([str(exe)], check=True)
