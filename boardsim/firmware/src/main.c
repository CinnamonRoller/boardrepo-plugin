/* boardsim example firmware: read a bus voltage through a resistor divider.
 *
 *   VBUS --[R_TOP]--+--[R_BOT]-- GND
 *                   +--> ADC pin (PA0)
 *
 * Prints a banner, then for N_SAMPLES conversions:
 *   "ADC ch=<ch> raw=<code>"   (12-bit right-aligned code)
 *   "VBUS=<V>.<cV> V"          (bus voltage = raw * VREF/4095 * (R_TOP+R_BOT)/R_BOT)
 * and finally "DONE". Integer arithmetic only (no FPU on Cortex-M0+).
 * Build-time parameters (-D...): R_TOP_OHM, R_BOT_OHM, VREF_MV, ADC_CHANNEL, N_SAMPLES,
 * FAULT_TEST (execute an undefined instruction after the banner, to test fault detection).
 */
#include "chip.h"

#ifndef R_TOP_OHM
#define R_TOP_OHM 100000u
#endif
#ifndef R_BOT_OHM
#define R_BOT_OHM 10000u
#endif
#ifndef VREF_MV
#define VREF_MV 3300u
#endif
#ifndef N_SAMPLES
#define N_SAMPLES 3
#endif
#define ADC_TIMEOUT 100000u

volatile int uart_ready;

static void uart_putc(char c)
{
    while (!(USART_ISR & USART_ISR_TXE)) { }
    USART_TDR = (uint32_t)c;
}

void uart_puts(const char *s)
{
    while (*s) uart_putc(*s++);
}

static void uart_putu(uint32_t v)
{
    char buf[11];
    int i = 0;
    do { buf[i++] = (char)('0' + v % 10u); v /= 10u; } while (v);
    while (i) uart_putc(buf[--i]);
}

static void clocks_and_pins(void)
{
#if defined(CHIP_STM32G0)
    RCC_IOPENR |= 1u << 0;            /* GPIOA */
    RCC_APBENR1 |= 1u << 17;          /* USART2 */
    RCC_APBENR2 |= 1u << 20;          /* ADC */
    GPIOA_AFRL = (GPIOA_AFRL & ~(0xFFu << 8)) | (0x11u << 8);   /* PA2/PA3 AF1 */
#else
    RCC_AHB2ENR |= (1u << 0) | (1u << 13);   /* GPIOA, ADC12 */
    RCC_APB1ENR1 |= 1u << 17;                /* USART2 */
    GPIOA_AFRL = (GPIOA_AFRL & ~(0xFFu << 8)) | (0x77u << 8);   /* PA2/PA3 AF7 */
#endif
    GPIOA_MODER = (GPIOA_MODER & ~(0xFu << 4)) | (0xAu << 4);   /* PA2/PA3 alternate */
    GPIOA_MODER |= 3u << 0;                                     /* PA0 analog */
}

static void uart_init(void)
{
    USART_BRR = 16000000u / 115200u;  /* HSI16 */
    USART_CR1 = (1u << 3) | (1u << 0); /* TE | UE */
    uart_ready = 1;
}

static int adc_init(void)
{
    uint32_t t = ADC_TIMEOUT;
    ADC_CR |= ADC_CR_ADVREGEN;
#if defined(CHIP_STM32G0)
    ADC_CHSELR = 1u << ADC_CHANNEL;
#else
    ADC_CR &= ~(1u << 29);            /* DEEPPWD off */
    ADC_SQR1 = (uint32_t)ADC_CHANNEL << 6;   /* L=0 (1 conversion), SQ1=channel */
#endif
    ADC_CFGR1 &= ~(3u << 3);          /* 12-bit, right aligned */
    ADC_ISR = ADC_ISR_ADRDY;          /* clear */
    ADC_CR |= ADC_CR_ADEN;
    while (!(ADC_ISR & ADC_ISR_ADRDY)) { if (!--t) return -1; }
    return 0;
}

static int adc_read(uint32_t *code)
{
    uint32_t t = ADC_TIMEOUT;
    /* previous sequence must have ended (hardware clears ADSTART at end of sequence) */
    while (ADC_CR & ADC_CR_ADSTART) { if (!--t) return -1; }
    t = ADC_TIMEOUT;
    ADC_CR |= ADC_CR_ADSTART;
    while (!(ADC_ISR & ADC_ISR_EOC)) { if (!--t) return -1; }
    *code = ADC_DR & 0xFFFFu;
    return 0;
}

int main(void)
{
    clocks_and_pins();
    uart_init();
    uart_puts("\r\nboardsim-fw vbus-monitor v1 (" CHIP_NAME ")\r\n");
    uart_puts("divider ");
    uart_putu(R_TOP_OHM); uart_puts("/"); uart_putu(R_BOT_OHM);
    uart_puts(" vref_mV="); uart_putu(VREF_MV); uart_puts("\r\n");

#ifdef FAULT_TEST
    uart_puts("fault test: executing UDF\r\n");
    __asm volatile ("udf #0");          /* undefined instruction -> HardFault */
#endif
    if (adc_init()) { uart_puts("ERROR: ADC not ready\r\n"); return 1; }

    for (int i = 0; i < N_SAMPLES; i++) {
        uint32_t raw;
        if (adc_read(&raw)) { uart_puts("ERROR: ADC timeout\r\n"); return 1; }
        /* centivolts, rounded: raw*VREF*(Rt+Rb)*100 / (4095*1000*Rb) */
        uint64_t num = (uint64_t)raw * VREF_MV * (R_TOP_OHM + R_BOT_OHM);
        uint64_t den = (uint64_t)4095u * 10u * R_BOT_OHM;
        uint32_t cv = (uint32_t)((num + den / 2u) / den);
        uart_puts("ADC ch="); uart_putu(ADC_CHANNEL);
        uart_puts(" raw="); uart_putu(raw); uart_puts("\r\n");
        uart_puts("VBUS="); uart_putu(cv / 100u); uart_putc('.');
        uart_putc((char)('0' + (cv / 10u) % 10u)); uart_putc((char)('0' + cv % 10u));
        uart_puts(" V\r\n");
    }
    uart_puts("DONE\r\n");
    return 0;
}
