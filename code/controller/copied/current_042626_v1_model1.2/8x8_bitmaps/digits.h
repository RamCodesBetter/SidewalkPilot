#pragma once

#include <stdint.h>

// Each digit occupies eight row bytes. A bit selects one LED column; changing a byte changes
// one row, not the whole symbol.
const uint8_t IMAGES[][8] = {{0b00000000, 0b00011000, 0b00011000, 0b00111000, 0b00011000,
                              0b00011000, 0b00011000, 0b01111110},
                             {0b00000000, 0b00111100, 0b01100110, 0b00000110, 0b00001100,
                              0b00110000, 0b01100000, 0b01111110},
                             {0b00000000, 0b00111100, 0b01100110, 0b00000110, 0b00011100,
                              0b00000110, 0b01100110, 0b00111100},
                             {0b00000000, 0b00001100, 0b00011100, 0b00101100, 0b01001100,
                              0b01111110, 0b00001100, 0b00001100},
                             {0b00000000, 0b01111110, 0b01100000, 0b01111100, 0b00000110,
                              0b00000110, 0b01100110, 0b00111100},
                             {0b00000000, 0b00111100, 0b01100110, 0b01100000, 0b01111100,
                              0b01100110, 0b01100110, 0b00111100},
                             {0b00000000, 0b01111110, 0b01100110, 0b00001100, 0b00001100,
                              0b00011000, 0b00011000, 0b00011000},
                             {0b00000000, 0b00111100, 0b01100110, 0b01100110, 0b00111100,
                              0b01100110, 0b01100110, 0b00111100},
                             {0b00000000, 0b00111100, 0b01100110, 0b01100110, 0b00111110,
                              0b00000110, 0b01100110, 0b00111100},
                             {0b00000000, 0b00111100, 0b01100110, 0b01101110, 0b01110110,
                              0b01100110, 0b01100110, 0b00111100},
                             {0b00000000, 0b01000110, 0b11001001, 0b01001011, 0b01001101,
                              0b01001001, 0b01001001, 0b11100110}};
// sizeof(IMAGES) counts bytes in this entire array, not the number of characters drawn. Each
// uint8_t is one byte and exactly eight bytes form one glyph, so dividing by eight gives the
// number of valid glyph indices. This calculation works on the array itself, not on a pointer to
// it.
const int IMAGES_LEN = sizeof(IMAGES) / 8;
