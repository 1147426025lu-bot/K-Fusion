/*
 * File: ROSACE_LET.h
 * Author: Matthias Becker <mabecker@kth.se>
 *
 * SPDX-License-Identifier: MIT
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy of
 * this software and associated documentation files (the "Software"), to deal in
 * the Software without restriction, including without limitation the rights to
 * use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
 * the Software, and to permit persons to whom the Software is furnished to do so,
 * subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
 * FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
 * COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
 * IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
 * CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
 *
 */
#ifndef ROSACE_LET_H
#define ROSACE_LET_H

#include "let.h"

/* Configuration from properties.txt */
#define NB_STEPS    30000.0
#define VA_C        0.0
#define H_C         11000.0
#define VA_INIT     230.0
#define H_INIT      10000.0

#define delta_th_eq (1.5868660794926)
#define delta_e_eq (0.012009615652468)
extern const double h_eq;
extern const double Va_eq;
#ifndef NBMAX_SAMPLE
//#define NBMAX_SAMPLE (6000000/4)
/* To fit on the target hardware, keep only 2 records. Minimum needed to print retults. */
#define NBMAX_SAMPLE (2)
#endif
typedef enum SAMPLE_RANK {
  SPL_T, SPL_VA,SPL_AZ,SPL_Q,SPL_VZ,SPL_H,
  SPL_DELTA_TH_C, SPL_DELTA_E_C,
  SPL_SIZE
} SampleRank_t;
extern double sample[SPL_SIZE][NBMAX_SAMPLE];

/* Define the core masks to set task affinity in FreeRTOS. */
#ifndef CORE_0
#define CORE_0  ((UBaseType_t)0x01<<0)
#endif
#ifndef CORE_1
#define CORE_1  ((UBaseType_t)0x01<<1)
#endif

/**
 * @brief Initialize the global labels and all LET tasks.
 *
 * @return UBaseType_t      pdTRUE if success, pdFALSE otherwise.
 */
UBaseType_t xInitRosace_let(void);

/**
 * @brief Initialization function of LET task h_filter_100.
 */
 void vH_filter_100_init();

 /**
 * @brief Job function of LET h_filter_100.
 */
void vH_filter_100_job(void);

/**
 * @brief Initialization function of LET task az_filter_100.
 */
 void vAz_filter_100_init();

 /**
 * @brief Job function of LET az_filter_100.
 */
void vAz_filter_100_job(void);

/**
 * @brief Initialization function of LET task vz_filter_100.
 */
 void vVz_filter_100_init();

 /**
 * @brief Job function of LET vz_filter_100.
 */
void vVz_filter_100_job(void);

/**
 * @brief Initialization function of LET task q_filter_100.
 */
 void vQ_filter_100_init();

 /**
 * @brief Job function of LET q_filter_100.
 */
void vQ_filter_100_job(void);

/**
 * @brief Initialization function of LET task va_filter_100.
 */
 void vVa_filter_100_init();

 /**
 * @brief Job function of LET va_filter_100.
 */
void vVa_filter_100_job(void);

/**
 * @brief Initialization function of LET task va_control_50.
 */
 void vVa_control_50_init();

 /**
 * @brief Job function of LET va_control_50.
 */
void vVa_control_50_job(void);

/**
 * @brief Initialization function of LET task altitute_hold_50.
 */
 void vAltitute_hold_50_init();

 /**
 * @brief Job function of LET altitute_hold_50.
 */
void vAltitute_hold_50_job(void);

/**
 * @brief Initialization function of LET task vz_control_200.
 */
 void vVz_control_200_init();

 /**
 * @brief Job function of LET vz_control_200.
 */
void vVz_control_200_job(void);

/**
 * @brief Initialization function of LET task engine.
 */
 void vEngine_init();

 /**
 * @brief Job function of LET engine.
 */
void vEngine_job(void);

/**
 * @brief Initialization function of LET task elevator.
 */
 void vElevator_init();

 /**
 * @brief Job function of LET elevator.
 */
void vElevator_job(void);

/**
 * @brief Initialization function of LET task aircraft_dynamics.
 */
 void vAircraft_dynamics_init();

 /**
 * @brief Job function of LET aircraft_dynamics.
 */
void vAircraft_dynamics_job(void);

#endif /* ROSACE_LET_H */

