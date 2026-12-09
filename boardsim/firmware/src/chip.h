/* Register definitions for the two supported targets (direct register access, no HAL).
 * Select with -DCHIP_STM32G0 or -DCHIP_STM32G4. Values from RM0444 (G0) / RM0440 (G4). */
#ifndef CHIP_H
#define CHIP_H
#include <stdint.h>
#define REG(addr) (*(volatile uint32_t *)(addr))

#if defined(CHIP_STM32G0)
#define CHIP_NAME      "STM32G0"
#define RCC_BASE       0x40021000u
#define RCC_IOPENR     REG(RCC_BASE + 0x34)
#define RCC_APBENR1    REG(RCC_BASE + 0x3C)
#define RCC_APBENR2    REG(RCC_BASE + 0x40)
#define GPIOA_BASE     0x50000000u
#define USART2_BASE    0x40004400u
#define ADC_BASE       0x40012400u
#define ADC_CHSELR     REG(ADC_BASE + 0x28)
#ifndef ADC_CHANNEL
#define ADC_CHANNEL    0           /* PA0 = ADC_IN0 */
#endif

#elif defined(CHIP_STM32G4)
#define CHIP_NAME      "STM32G4"
#define RCC_BASE       0x40021000u
#define RCC_AHB2ENR    REG(RCC_BASE + 0x4C)
#define RCC_APB1ENR1   REG(RCC_BASE + 0x58)
#define GPIOA_BASE     0x48000000u
#define USART2_BASE    0x40004400u
#define ADC_BASE       0x50000000u /* ADC1 */
#define ADC_SQR1       REG(ADC_BASE + 0x30)
#ifndef ADC_CHANNEL
#define ADC_CHANNEL    1           /* PA0 = ADC1_IN1 */
#endif
#else
#error "define CHIP_STM32G0 or CHIP_STM32G4"
#endif

/* GPIO */
#define GPIOA_MODER    REG(GPIOA_BASE + 0x00)
#define GPIOA_AFRL     REG(GPIOA_BASE + 0x20)
/* USART (same IP on G0 and G4) */
#define USART_CR1      REG(USART2_BASE + 0x00)
#define USART_BRR      REG(USART2_BASE + 0x0C)
#define USART_ISR      REG(USART2_BASE + 0x1C)
#define USART_TDR      REG(USART2_BASE + 0x28)
#define USART_ISR_TXE  (1u << 7)
/* ADC (common offsets on G0 and G4) */
#define ADC_ISR        REG(ADC_BASE + 0x00)
#define ADC_CR         REG(ADC_BASE + 0x08)
#define ADC_CFGR1      REG(ADC_BASE + 0x0C)
#define ADC_DR         REG(ADC_BASE + 0x40)
#define ADC_ISR_ADRDY  (1u << 0)
#define ADC_ISR_EOC    (1u << 2)
#define ADC_CR_ADEN    (1u << 0)
#define ADC_CR_ADSTART (1u << 2)
#define ADC_CR_ADVREGEN (1u << 28)
#endif
