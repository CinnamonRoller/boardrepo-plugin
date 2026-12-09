/* STM32G0 (smallest common denominator of G071/G0B1): 128 KiB flash, 36 KiB RAM.
   Renode's stm32g0.repl maps 128 KiB flash and 48 KiB RAM. */
MEMORY
{
  FLASH (rx)  : ORIGIN = 0x08000000, LENGTH = 128K
  RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 36K
}
INCLUDE sections.ld
