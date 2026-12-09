/* Minimal Cortex-M startup: vector table, .data copy, .bss zero, call main().
 * Faults print "FAULT: HardFault" (if the UART is up) and spin in fault_loop(),
 * which boardsim detects by comparing the final PC with the symbol address. */
#include <stdint.h>

extern uint32_t _sidata, _sdata, _edata, _sbss, _ebss, _estack;
int main(void);
void uart_puts(const char *s);
extern volatile int uart_ready;

void __attribute__((noinline, noreturn)) fault_loop(void)
{
    for (;;) { __asm volatile ("nop"); }
}

void Reset_Handler(void)
{
    uint32_t *src = &_sidata, *dst = &_sdata;
    while (dst < &_edata) *dst++ = *src++;
    for (dst = &_sbss; dst < &_ebss; ) *dst++ = 0;
    main();
    for (;;) { __asm volatile ("wfi"); }
}

void HardFault_Handler(void)
{
    if (uart_ready) uart_puts("FAULT: HardFault\r\n");
    fault_loop();
}

void Default_Handler(void)
{
    if (uart_ready) uart_puts("FAULT: unexpected IRQ\r\n");
    fault_loop();
}

void NMI_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SVC_Handler(void) __attribute__((weak, alias("Default_Handler")));
void PendSV_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SysTick_Handler(void) __attribute__((weak, alias("Default_Handler")));

/* 16 core vectors + 32 IRQs (all go to Default_Handler; this firmware polls). */
__attribute__((section(".isr_vector"), used))
void (*const vector_table[16 + 32])(void) = {
    (void (*)(void))(&_estack),
    Reset_Handler, NMI_Handler, HardFault_Handler,
    HardFault_Handler, HardFault_Handler, HardFault_Handler, /* MemManage/Bus/Usage (M4) */
    0, 0, 0, 0,
    SVC_Handler, 0, 0, PendSV_Handler, SysTick_Handler,
    [16 ... 47] = Default_Handler,
};
