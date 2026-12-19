/*
 * File: ROSACE_LET.c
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
#pragma GCC optimize ("O0")   /* Add the pragma while debugging. */

#include <stdio.h>  /* For printf(). */
#include "pico/stdlib.h"
#include <math.h>
#include <string.h> /* For memcpy(). */
#include <stddef.h>
#include "ROSACE_LET.h"

/** START USER CODE ***/

/* Init values*/
double va_init = 0.0;
const double az_init = 0.000006963226284;
const double q_init = 0.0;
const double vz_init = 0.0;
double h_init = 0.0;
const double delta_th_c_init = 1.586866079492600;
const double delta_e_c_init = 0.012009615652468;

double va_c_exp = 0.0;
double h_c_exp = 0.0;

double nb_simulation_steps = 0.0;

/* Period/Frequency of the nodes */
const double dt = 1.0 / 200.0;
const double dt_de = 1.0 / 200.0;
const double dt_dx = 1.0 / 200.0;

/* Controller parameters */
/* Altitude hold */
const double Kp_h = 0.1014048;
const double Ki_h = 0.0048288;
const double h_switch = 50.0;

const double Vz_c = -2.5;
const double Va_c = 0.0;
const double h_c = 11000;

/* Va Speed controller */
const double K1_intVa = 0.049802610664357;
const double K1_Va = -0.486813084356079;
const double K1_Vz = -0.077603095495388;
const double K1_q = 21.692383376322041;

/* Vz Speed controller */
const double K2_intVz = 0.000627342822264;
const double K2_Vz = -0.003252836726554;
const double K2_q = 0.376071446897134;
const double K2_az = -0.001566907423747;

/* Trimming parameters */
const double h_eq = 10000.0;
const double Va_eq = 230.0;
const double Vz_eq = 0.0;
const double alpha_eq = 0.026485847681737;
const double theta_eq = 0.026485847681737;

/* Atmosphere parameters */
const double rho0 = 1.225;
const double g0 = 9.80665;
const double T0_0 = 288.15;
const double T0_h = -0.0065;
const double Rs = 287.05;

/* Aircraft parameters */
const double masse = 57837.5;
const double I_y = 3781272.0;
const double S = 122.6;
const double cbar = 4.29;
const double CD_0 = 0.016;
const double CD_alpha = 2.5;
const double CD_deltae = 0.05;
const double CL_alpha = 5.5;
const double CL_deltae = 0.193;
const double alpha_0 = -0.05;
const double Cm_0 = 0.04;
const double Cm_alpha = -0.83;
const double Cm_deltae = -1.5;
const double Cm_q = -30;

/* in-memory buffer for traces */
double sample[SPL_SIZE][NBMAX_SAMPLE];
static unsigned long instant = 0;
static unsigned long sample_instant = 0;

#define FMTFLOAT "%5.15f"

#define MAX_SIZE  1000

typedef int c_int;

typedef unsigned c_bool;

typedef struct {
    double h;
    double az;
    double vz;
    double q;
    double va;
} AircraftDynamicsOutput;

void InitOuputVZC(void);

//void print_inmemory_sample();
void print_simulator_outs_t(AircraftDynamicsOutput *outputs);

void StopCaseStudy(void);

void PrintAllLabels(void);

/** STOP USER CODE ***/

 /* Label handles. */
static label_t h_label;
static label_t az_label;
static label_t vz_label;
static label_t q_label;
static label_t va_label;
static label_t hf_label;
static label_t azf_label;
static label_t vzf_label;
static label_t qf_label;
static label_t vaf_label;
static label_t vz_c_label;
static label_t h_c_label;
static label_t va_c_label;
static label_t delta_thc_label;
static label_t delta_ec_label;
static label_t t_label;
static label_t delta_e_label;

/* Task handles. */
static LetTask_t h_filter_100;
static LetTask_t az_filter_100;
static LetTask_t vz_filter_100;
static LetTask_t q_filter_100;
static LetTask_t va_filter_100;
static LetTask_t va_control_50;
static LetTask_t altitute_hold_50;
static LetTask_t vz_control_200;
static LetTask_t engine;
static LetTask_t elevator;
static LetTask_t aircraft_dynamics;

/* Data buffers used for communication. */
static double h_filter_100_h_data_read;
static double h_filter_100_hf_data_write;
static double az_filter_100_az_data_read;
static double az_filter_100_azf_data_write;
static double vz_filter_100_Vz_data_read;
static double vz_filter_100_Vzf_data_write;
static double q_filter_100_q_data_read;
static double q_filter_100_qf_data_write;
static double va_filter_100_Va_data_read;
static double va_filter_100_Vaf_data_write;
static double va_control_50_Va_c_data_read;
static double va_control_50_Vaf_data_read;
static double va_control_50_Vzf_data_read;
static double va_control_50_qf_data_read;
static double va_control_50_delta_thc_data_write;
static double altitute_hold_50_hf_data_read;
static double altitute_hold_50_h_c_data_read;
static double altitute_hold_50_Vz_c_data_write;
static double vz_control_200_Vzf_data_read;
static double vz_control_200_Vz_c_data_read;
static double vz_control_200_qf_data_read;
static double vz_control_200_azf_data_read;
static double vz_control_200_delta_ec_data_write;
static double engine_delta_thc_data_read;
static double engine_T_data_write;
static double elevator_delta_ec_data_read;
static double elevator_delta_e_data_write;
static double aircraft_dynamics_T_data_read;
static double aircraft_dynamics_delta_e_data_read;
static double aircraft_dynamics_h_data_write;
static double aircraft_dynamics_az_data_write;
static double aircraft_dynamics_Vz_data_write;
static double aircraft_dynamics_q_data_write;
static double aircraft_dynamics_Va_data_write;
/*
 * @brief Struct to hold all pointers to input labels of task h_filter_100
 */
static struct h_filter_100_input_t {
   double* h;
} h_filter_100_input;

/*
 * @brief Struct to hold all pointers to output labels of task h_filter_100
 */
static struct h_filter_100_output_t {
   double* hf;
} h_filter_100_output;

/*
 * @brief Struct to hold all pointers to input labels of task az_filter_100
 */
static struct az_filter_100_input_t {
   double* az;
} az_filter_100_input;

/*
 * @brief Struct to hold all pointers to output labels of task az_filter_100
 */
static struct az_filter_100_output_t {
   double* azf;
} az_filter_100_output;

/*
 * @brief Struct to hold all pointers to input labels of task vz_filter_100
 */
static struct vz_filter_100_input_t {
   double* vz;
} vz_filter_100_input;

/*
 * @brief Struct to hold all pointers to output labels of task vz_filter_100
 */
static struct vz_filter_100_output_t {
   double* vzf;
} vz_filter_100_output;

/*
 * @brief Struct to hold all pointers to input labels of task q_filter_100
 */
static struct q_filter_100_input_t {
   double* q;
} q_filter_100_input;

/*
 * @brief Struct to hold all pointers to output labels of task q_filter_100
 */
static struct q_filter_100_output_t {
   double* qf;
} q_filter_100_output;

/*
 * @brief Struct to hold all pointers to input labels of task va_filter_100
 */
static struct va_filter_100_input_t {
   double* va;
} va_filter_100_input;

/*
 * @brief Struct to hold all pointers to output labels of task va_filter_100
 */
static struct va_filter_100_output_t {
   double* vaf;
} va_filter_100_output;

/*
 * @brief Struct to hold all pointers to input labels of task va_control_50
 */
static struct va_control_50_input_t {
   double* va_c;
   double* vaf;
   double* vzf;
   double* qf;
} va_control_50_input;

/*
 * @brief Struct to hold all pointers to output labels of task va_control_50
 */
static struct va_control_50_output_t {
   double* delta_thc;
} va_control_50_output;

/*
 * @brief Struct to hold all pointers to input labels of task altitute_hold_50
 */
static struct altitute_hold_50_input_t {
   double* hf;
   double* h_c;
} altitute_hold_50_input;

/*
 * @brief Struct to hold all pointers to output labels of task altitute_hold_50
 */
static struct altitute_hold_50_output_t {
   double* vz_c;
} altitute_hold_50_output;

/*
 * @brief Struct to hold all pointers to input labels of task vz_control_200
 */
static struct vz_control_200_input_t {
   double* vzf;
   double* vz_c;
   double* qf;
   double* azf;
} vz_control_200_input;

/*
 * @brief Struct to hold all pointers to output labels of task vz_control_200
 */
static struct vz_control_200_output_t {
   double* delta_ec;
} vz_control_200_output;

/*
 * @brief Struct to hold all pointers to input labels of task engine
 */
static struct engine_input_t {
   double* delta_thc;
} engine_input;

/*
 * @brief Struct to hold all pointers to output labels of task engine
 */
static struct engine_output_t {
   double* t;
} engine_output;

/*
 * @brief Struct to hold all pointers to input labels of task elevator
 */
static struct elevator_input_t {
   double* delta_ec;
} elevator_input;

/*
 * @brief Struct to hold all pointers to output labels of task elevator
 */
static struct elevator_output_t {
   double* delta_e;
} elevator_output;

/*
 * @brief Struct to hold all pointers to input labels of task aircraft_dynamics
 */
static struct aircraft_dynamics_input_t {
   double* t;
   double* delta_e;
} aircraft_dynamics_input;

/*
 * @brief Struct to hold all pointers to output labels of task aircraft_dynamics
 */
static struct aircraft_dynamics_output_t {
   double* h;
   double* az;
   double* vz;
   double* q;
   double* va;
} aircraft_dynamics_output;

/*************************************************************/
UBaseType_t xInitRosace_let(void) {

    /* Initialize the LET module. */
    if (xLetInit() == pdFALSE) {
        return pdFALSE;
    }

    /* Initialize the global labels. */
    if (xLetInitLabel("h", sizeof(double), &h_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("az", sizeof(double), &az_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Vz", sizeof(double), &vz_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("q", sizeof(double), &q_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Va", sizeof(double), &va_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("hf", sizeof(double), &hf_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("azf", sizeof(double), &azf_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Vzf", sizeof(double), &vzf_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("qf", sizeof(double), &qf_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Vaf", sizeof(double), &vaf_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Vz_c", sizeof(double), &vz_c_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("h_c", sizeof(double), &h_c_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("Va_c", sizeof(double), &va_c_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("delta_thc", sizeof(double), &delta_thc_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("delta_ec", sizeof(double), &delta_ec_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("T", sizeof(double), &t_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;
    if (xLetInitLabel("delta_e", sizeof(double), &delta_e_label,  LET_COM_COPY ) == pdFALSE) return pdFALSE;

    /* Initialize global variables. */
    *((double*)hf_label.pxData) = H_INIT;
    *((double*)azf_label.pxData) = az_init;
    *((double*)vzf_label.pxData) = vz_init;
    *((double*)qf_label.pxData) = q_init;
    *((double*)vaf_label.pxData) = VA_INIT;
    *((double*)delta_thc_label.pxData) = delta_th_c_init;
    *((double*)delta_ec_label.pxData) = delta_e_c_init;
    *((double*)va_c_label.pxData) =  VA_C;
    *((double*)h_c_label.pxData) = H_C;
    nb_simulation_steps = NB_STEPS;
    *((double*)az_label.pxData) =  az_init;
    *((double*)h_label.pxData) =  H_INIT;
    *((double*)q_label.pxData) =  q_init;
    *((double*)va_label.pxData) =  VA_INIT;
    *((double*)vz_label.pxData) =  vz_init;

   InitOuputVZC();

   // Set the initial value of the label
   *((double*)delta_thc_label.pxData) =  delta_th_c_init;
   // Connect the local label buffer to the local data
   engine_input.delta_thc = &engine_delta_thc_data_read;
   engine_output.t = &engine_T_data_write;
   // Call the engine function. To do this, labels are manually copied for READ and WRITE
   memcpy((void*)engine_input.delta_thc, delta_thc_label.pxData, delta_thc_label.uSize);
   vEngine_job();
   memcpy(t_label.pxData, (void*)engine_output.t, t_label.uSize);

    // Set the initial value of the label
    *((double*)delta_ec_label.pxData) =  delta_e_c_init;
    // Connect the local label buffer to the local data
    elevator_input.delta_ec = &elevator_delta_ec_data_read;
    elevator_output.delta_e = &elevator_delta_e_data_write;
    // Call the elevator function. To do this, labels are manually copied for READ and WRITE
    memcpy((void*)elevator_input.delta_ec, delta_ec_label.pxData, delta_ec_label.uSize);
    vElevator_job();
    memcpy(delta_e_label.pxData, (void*)elevator_output.delta_e, delta_e_label.uSize);

    sample[SPL_DELTA_TH_C][sample_instant] = delta_th_c_init;
    sample[SPL_DELTA_E_C][sample_instant] = delta_e_c_init;

    /* Create the LET tasks. */
    if (xLetTaskCreate( vH_filter_100_init, vH_filter_100_job, "h_filter_100", 500, 5, 10, 10, 0, CORE_1, &h_filter_100) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vAz_filter_100_init, vAz_filter_100_job, "az_filter_100", 500, 5, 10, 10, 0, CORE_1, &az_filter_100) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vVz_filter_100_init, vVz_filter_100_job, "vz_filter_100", 500, 5, 10, 10, 0, CORE_1, &vz_filter_100) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vQ_filter_100_init, vQ_filter_100_job, "q_filter_100", 500, 5, 10, 10, 0, CORE_1, &q_filter_100) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vVa_filter_100_init, vVa_filter_100_job, "va_filter_100", 500, 5, 10, 10, 0, CORE_1, &va_filter_100) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vVa_control_50_init, vVa_control_50_job, "va_control_50", 500, 5, 20, 20, 0, CORE_1, &va_control_50) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vAltitute_hold_50_init, vAltitute_hold_50_job, "altitute_hold_50", 500, 5, 20, 20, 0, CORE_1, &altitute_hold_50) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vVz_control_200_init, vVz_control_200_job, "vz_control_200", 500, 5, 20, 20, 0, CORE_1, &vz_control_200) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vEngine_init, vEngine_job, "engine", 500, 5, 5, 5, 0, CORE_0, &engine) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vElevator_init, vElevator_job, "elevator", 500, 5, 5, 5, 0, CORE_0, &elevator) == pdFALSE) return pdFALSE;
    if (xLetTaskCreate( vAircraft_dynamics_init, vAircraft_dynamics_job, "aircraft_dynamics", 500, 5, 5, 5, 0, CORE_0, &aircraft_dynamics) == pdFALSE) return pdFALSE;

    /* The on-board LED of the Raspberry Pi Pico (2) is used to indicate that the execution finished. */
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    gpio_put(PICO_DEFAULT_LED_PIN, false);  /* Off at startup. */

    return pdTRUE;
}
/*-----------------------------------------------------------*/

void vH_filter_100_init() {

    h_filter_100_input.h = &h_filter_100_h_data_read;
    h_filter_100_output.hf = &h_filter_100_hf_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&h_filter_100, &h_label, (void*) &h_filter_100_input.h);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&h_filter_100, &hf_label, (void*) &h_filter_100_output.hf);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vH_filter_100_job(void) {
    /*
     * Input data pointers are stored in struct: h_filter_100_input
     * Output data pointers are stored in struct: h_filter_100_output
     */

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    static unsigned short debut = 1;
    /* 100 Hz coefficients */
    static double a0 = 0.766000101841272, a1 = -1.734903205885821;
    static double b0 = 0.014857648981438, b1 = 0.016239246974013;

    if (debut) {
        debut = 0;
        x1 = h_eq * (1.0 + a1 - b1);
        x2 = h_eq;
    }
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * (*h_filter_100_input.h);
    x2_tmp = x1 - a1 * x2 + b1 * (*h_filter_100_input.h);
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;

    *h_filter_100_output.hf = y;
}
/*-----------------------------------------------------------*/

void vAz_filter_100_init() {

    az_filter_100_input.az = &az_filter_100_az_data_read;
    az_filter_100_output.azf = &az_filter_100_azf_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&az_filter_100, &az_label, (void*) &az_filter_100_input.az);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&az_filter_100, &azf_label, (void*) &az_filter_100_output.azf);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vAz_filter_100_job(void) {
    /*
     * Input data pointers are stored in struct: az_filter_100_input
     * Output data pointers are stored in struct: az_filter_100_output
     */

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    static unsigned short debut = 1;
    /* 100 Hz coefficient */
    static double a0 = 0.411240701442774, a1 = -1.158045899830964;
    static double b0 = 0.107849979167580, b1 = 0.145344822444230;

    if (debut) {
        debut = 0;
        x1 = 0.0;
        x2 = 0.0;
    }
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * (*az_filter_100_input.az);
    x2_tmp = x1 - a1 * x2 + b1 * (*az_filter_100_input.az);
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;

    *az_filter_100_output.azf = y;
}
/*-----------------------------------------------------------*/

void vVz_filter_100_init() {

    vz_filter_100_input.vz = &vz_filter_100_Vz_data_read;
    vz_filter_100_output.vzf = &vz_filter_100_Vzf_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&vz_filter_100, &vz_label, (void*) &vz_filter_100_input.vz);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&vz_filter_100, &vzf_label, (void*) &vz_filter_100_output.vzf);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vVz_filter_100_job(void) {
    /*
     * Input data pointers are stored in struct: vz_filter_100_input
     * Output data pointers are stored in struct: vz_filter_100_output
     */

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    static unsigned short debut = 1;
    /* 100 Hz coefficients */
    static double a0 = 0.956543675476034, a1 = -1.955578398054313;
    static double b0 = 0.000479064865372430, b1 = 0.000486212556348925;

    if (debut) {
        debut = 0;
        x1 = 0.0;
        x2 = 0.0;
    }
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * (*vz_filter_100_input.vz);
    x2_tmp = x1 - a1 * x2 + b1 * (*vz_filter_100_input.vz);
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;

    *vz_filter_100_output.vzf = y;
}
/*-----------------------------------------------------------*/

void vQ_filter_100_init() {

    q_filter_100_input.q = &q_filter_100_q_data_read;
    q_filter_100_output.qf = &q_filter_100_qf_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&q_filter_100, &q_label, (void*) &q_filter_100_input.q);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&q_filter_100, &qf_label, (void*) &q_filter_100_output.qf);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vQ_filter_100_job(void) {
    /*
     * Input data pointers are stored in struct: q_filter_100_input
     * Output data pointers are stored in struct: q_filter_100_output
     */

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    static unsigned short debut = 1;
    /* 100 Hz coefficients */
    static double a0 = 0.766000101841272, a1 = -1.734903205885821;
    static double b0 = 0.014857648981438, b1 = 0.016239246974013;

    if (debut) {
        debut = 0;
        x1 = 0.0;
        x2 = 0.0;
    }
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * (*q_filter_100_input.q);
    x2_tmp = x1 - a1 * x2 + b1 * (*q_filter_100_input.q);
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;

    *q_filter_100_output.qf = y;
}
/*-----------------------------------------------------------*/

void vVa_filter_100_init() {

    va_filter_100_input.va = &va_filter_100_Va_data_read;
    va_filter_100_output.vaf = &va_filter_100_Vaf_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&va_filter_100, &va_label, (void*) &va_filter_100_input.va);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&va_filter_100, &vaf_label, (void*) &va_filter_100_output.vaf);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vVa_filter_100_job(void) {
    /*
     * Input data pointers are stored in struct: va_filter_100_input
     * Output data pointers are stored in struct: va_filter_100_output
     */

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    static unsigned short debut = 1;
    /* 100 Hz coefficients */
    static double a0 = 0.956543675476034, a1 = -1.955578398054313;
    static double b0 = 0.000479064865372430, b1 = 0.000486212556348925;

    if (debut) {
        debut = 0;
        x1 = Va_eq * (1.0 + a1 - b1);
        x2 = Va_eq;
    }
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * (*va_filter_100_input.va);
    x2_tmp = x1 - a1 * x2 + b1 * (*va_filter_100_input.va);
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;

    *va_filter_100_output.vaf = y;
}
/*-----------------------------------------------------------*/

void vVa_control_50_init() {

    va_control_50_input.va_c = &va_control_50_Va_c_data_read;
    va_control_50_input.vaf = &va_control_50_Vaf_data_read;
    va_control_50_input.vzf = &va_control_50_Vzf_data_read;
    va_control_50_input.qf = &va_control_50_qf_data_read;
    va_control_50_output.delta_thc = &va_control_50_delta_thc_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&va_control_50, &va_c_label, (void*) &va_control_50_input.va_c);
    xLetTaskRegisterRead(&va_control_50, &vaf_label, (void*) &va_control_50_input.vaf);
    xLetTaskRegisterRead(&va_control_50, &vzf_label, (void*) &va_control_50_input.vzf);
    xLetTaskRegisterRead(&va_control_50, &qf_label, (void*) &va_control_50_input.qf);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&va_control_50, &delta_thc_label, (void*) &va_control_50_output.delta_thc);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vVa_control_50_job(void) {
    /*
     * Input data pointers are stored in struct: va_control_50_input
     * Output data pointers are stored in struct: va_control_50_output
     */

    static double y = 0.0;
    static double Ts_K1 = 1.0 / 50.0;
    static double integrator = 0.0;

    // Output
    y = K1_intVa * integrator + K1_Va * (*va_control_50_input.vaf - Va_eq) + K1_Vz * (*va_control_50_input.vzf) + K1_q * (*va_control_50_input.qf) + delta_th_eq;
    // State
    integrator += Ts_K1 * ((*va_control_50_input.va_c) - (*va_control_50_input.vaf) + Va_eq);

    *va_control_50_output.delta_thc = y;

    sample[SPL_DELTA_TH_C][sample_instant] = y;
}
/*-----------------------------------------------------------*/

void vAltitute_hold_50_init() {

    altitute_hold_50_input.hf = &altitute_hold_50_hf_data_read;
    altitute_hold_50_input.h_c = &altitute_hold_50_h_c_data_read;
    altitute_hold_50_output.vz_c = &altitute_hold_50_Vz_c_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&altitute_hold_50, &hf_label, (void*) &altitute_hold_50_input.hf);
    xLetTaskRegisterRead(&altitute_hold_50, &h_c_label, (void*) &altitute_hold_50_input.h_c);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&altitute_hold_50, &vz_c_label, (void*) &altitute_hold_50_output.vz_c);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vAltitute_hold_50_job(void) {
    /*
     * Input data pointers are stored in struct: altitute_hold_50_input
     * Output data pointers are stored in struct: altitute_hold_50_output
     */

    static double y = 0.0;
    static double Ts_h = 1.0 / 50.0;
    static double integrator = 532.2730285;

    if (((*altitute_hold_50_input.hf) - (*altitute_hold_50_input.h_c)) < -50) {
        // Output
        y = Vz_c;
    } else if (((*altitute_hold_50_input.hf) - (*altitute_hold_50_input.h_c)) > 50) {
        // Output
        y = -Vz_c;
    } else {
        // Output
        y = Kp_h * ((*altitute_hold_50_input.hf) - (*altitute_hold_50_input.h_c)) + Ki_h * integrator;
        // State
        integrator += Ts_h * ((*altitute_hold_50_input.hf) - (*altitute_hold_50_input.h_c));
    }

    *altitute_hold_50_output.vz_c = y;
}
/*-----------------------------------------------------------*/

void vVz_control_200_init() {

    vz_control_200_input.vzf = &vz_control_200_Vzf_data_read;
    vz_control_200_input.vz_c = &vz_control_200_Vz_c_data_read;
    vz_control_200_input.qf = &vz_control_200_qf_data_read;
    vz_control_200_input.azf = &vz_control_200_azf_data_read;
    vz_control_200_output.delta_ec = &vz_control_200_delta_ec_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&vz_control_200, &vzf_label, (void*) &vz_control_200_input.vzf);
    xLetTaskRegisterRead(&vz_control_200, &vz_c_label, (void*) &vz_control_200_input.vz_c);
    xLetTaskRegisterRead(&vz_control_200, &qf_label, (void*) &vz_control_200_input.qf);
    xLetTaskRegisterRead(&vz_control_200, &azf_label, (void*) &vz_control_200_input.azf);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&vz_control_200, &delta_ec_label, (void*) &vz_control_200_output.delta_ec);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vVz_control_200_job(void) {
    /*
     * Input data pointers are stored in struct: vz_control_200_input
     * Output data pointers are stored in struct: vz_control_200_output
     */

    static double y = 0.0;
    static double Ts_K2 = 1.0 / 50.0;
    static double integrator = 0.0;

    // Output
    y = K2_intVz * integrator + K2_Vz * (*vz_control_200_input.vzf) + K2_q * (*vz_control_200_input.qf) + K2_az * (*vz_control_200_input.azf) + delta_e_eq;
    // State
    integrator += Ts_K2 * ((*vz_control_200_input.vz_c) - (*vz_control_200_input.vzf));

    *vz_control_200_output.delta_ec = y;

    sample[SPL_DELTA_E_C][sample_instant] = y;
}
/*-----------------------------------------------------------*/

void vEngine_init() {

    engine_input.delta_thc = &engine_delta_thc_data_read;
    engine_output.t = &engine_T_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&engine, &delta_thc_label, (void*) &engine_input.delta_thc);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&engine, &t_label, (void*) &engine_output.t);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vEngine_job(void) {
    /*
     * Input data pointers are stored in struct: engine_input
     * Output data pointers are stored in struct: engine_output
     */

    static double y = delta_th_eq;
    static double x1 = delta_th_eq;
    static double x1_dot = 0.0;
    static double tau = 0.75;

    // Output
    y = 26350.0 * x1;
    // State Equation
    x1_dot = -tau * x1 + tau * (*engine_input.delta_thc);
    // Update State
    x1 += dt_dx * x1_dot;

    *engine_output.t = y;
}
/*-----------------------------------------------------------*/

void vElevator_init() {

    elevator_input.delta_ec = &elevator_delta_ec_data_read;
    elevator_output.delta_e = &elevator_delta_e_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&elevator, &delta_ec_label, (void*) &elevator_input.delta_ec);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&elevator, &delta_e_label, (void*) &elevator_output.delta_e);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vElevator_job(void) {
    /*
     * Input data pointers are stored in struct: elevator_input
     * Output data pointers are stored in struct: elevator_output
     */

    static double y = delta_e_eq;
    static double x1 = delta_e_eq;
    static double x2 = 0.0;
    static double x1_dot = 0.0, x2_dot = 0.0;
    static double omega = 25.0, xi = 0.85;

    // Output
    y = x1;
    // State Equation
    x1_dot = x2;
    x2_dot = -omega * omega * x1 - 2.0 * xi * omega * x2 + omega * omega * (*elevator_input.delta_ec);
    // Update State
    x1 += dt_de * x1_dot;
    x2 += dt_de * x2_dot;

    *elevator_output.delta_e = y;
}
/*-----------------------------------------------------------*/

void vAircraft_dynamics_init() {

    aircraft_dynamics_input.t = &aircraft_dynamics_T_data_read;
    aircraft_dynamics_input.delta_e = &aircraft_dynamics_delta_e_data_read;
    aircraft_dynamics_output.h = &aircraft_dynamics_h_data_write;
    aircraft_dynamics_output.az = &aircraft_dynamics_az_data_write;
    aircraft_dynamics_output.vz = &aircraft_dynamics_Vz_data_write;
    aircraft_dynamics_output.q = &aircraft_dynamics_q_data_write;
    aircraft_dynamics_output.va = &aircraft_dynamics_Va_data_write;

    /* Register read accesses. */
    xLetTaskRegisterRead(&aircraft_dynamics, &t_label, (void*) &aircraft_dynamics_input.t);
    xLetTaskRegisterRead(&aircraft_dynamics, &delta_e_label, (void*) &aircraft_dynamics_input.delta_e);

    /* Register write accesses. */
    xLetTaskRegisterWrite(&aircraft_dynamics, &h_label, (void*) &aircraft_dynamics_output.h);
    xLetTaskRegisterWrite(&aircraft_dynamics, &az_label, (void*) &aircraft_dynamics_output.az);
    xLetTaskRegisterWrite(&aircraft_dynamics, &vz_label, (void*) &aircraft_dynamics_output.vz);
    xLetTaskRegisterWrite(&aircraft_dynamics, &q_label, (void*) &aircraft_dynamics_output.q);
    xLetTaskRegisterWrite(&aircraft_dynamics, &va_label, (void*) &aircraft_dynamics_output.va);

    /**
     * Add additional user-code that should run at initialization here.
     */
}
/*-----------------------------------------------------------*/

void vAircraft_dynamics_job(void) {
    /*
     * Input data pointers are stored in struct: aircraft_dynamics_input
     * Output data pointers are stored in struct: aircraft_dynamics_output
     */

    static int debut = 1;
    static unsigned long step = 0;

    static double u = 0.0, w = 0.0, q = 0.0, theta = 0.0, h = 0.0;
    static double u_dot = 0.0, w_dot = 0.0, q_dot = 0.0, theta_dot = 0.0, h_dot = 0.0;

    static double CD = 0.0, CL = 0.0, Cm = 0.0;
    static double Xa = 0.0, Za = 0.0, Ma = 0.0;

    static double alpha = 0.0, qbar = 0.0, V = 0.0, rho = 0.0;

    if (debut) {
        debut = 0;
        u = Va_eq * cos(theta_eq);
        w = Va_eq * sin(theta_eq);
        q = 0.0;
        theta = theta_eq;
        h = h_eq;
    }

    rho = rho0 * pow(1.0 + T0_h / T0_0 * h, -g0 / (Rs * T0_h) - 1.0);
    alpha = atan(w / u);
    V = sqrt(u * u + w * w);
    qbar = 0.5 * rho * V * V;
    CL = CL_deltae * (*aircraft_dynamics_input.delta_e) + CL_alpha * (alpha - alpha_0);
    CD = CD_0 + CD_deltae * (*aircraft_dynamics_input.delta_e) + CD_alpha * (alpha - alpha_0) * (alpha - alpha_0);
    Cm = Cm_0 + Cm_deltae * (*aircraft_dynamics_input.delta_e) + Cm_alpha * alpha + 0.5 * Cm_q * q * cbar / V;
    Xa = -qbar * S * (CD * cos(alpha) - CL * sin(alpha));
    Za = -qbar * S * (CD * sin(alpha) + CL * cos(alpha));
    Ma = qbar * cbar * S * Cm;

    // Output
    *aircraft_dynamics_output.va = V;
    *aircraft_dynamics_output.vz = w * cos(theta) - u * sin(theta);
    *aircraft_dynamics_output.q = q;
    *aircraft_dynamics_output.az = g0 * cos(theta) + Za / masse;
    *aircraft_dynamics_output.h = h;
    // State Equation
    u_dot = -g0 * sin(theta) - q * w + (Xa + (*aircraft_dynamics_input.t)) / masse;
    w_dot = g0 * cos(theta) + q * u + Za / masse;
    q_dot = Ma / I_y;
    theta_dot = q;
    h_dot = u * sin(theta) - w * cos(theta);
    // Update State
    u += dt * u_dot;
    w += dt * w_dot;
    q += dt * q_dot;
    theta += dt * theta_dot;
    h += dt * h_dot;


    static double Time = 0.0;
    if ((instant % 4) == 0) { /* 50Hz print */
        sample_instant++;
        step++;

        if (NBMAX_SAMPLE == 2) {
            sample_instant = sample_instant % 2;    /* Keep only two records so fit on target hardware. */
        }

        sample[SPL_T][sample_instant] = Time;

        AircraftDynamicsOutput local_output_aircraft_dynamics_values;
        local_output_aircraft_dynamics_values.az = *aircraft_dynamics_output.az;
        local_output_aircraft_dynamics_values.h = *aircraft_dynamics_output.h;
        local_output_aircraft_dynamics_values.q = *aircraft_dynamics_output.q;
        local_output_aircraft_dynamics_values.va = *aircraft_dynamics_output.va;
        local_output_aircraft_dynamics_values.vz = *aircraft_dynamics_output.vz;

        print_simulator_outs_t(&local_output_aircraft_dynamics_values);
    }
    if (step >= nb_simulation_steps)
    {
        StopCaseStudy();    // exit(1)
    }

    instant++;
    Time = Time + dt;
}
/*-----------------------------------------------------------*/

void InitOuputVZC(void) {

    double hc = 11000;
    double hf;
    double h = h_init;

    static double y = 0.0;
    static double x1 = 0.0, x2 = 0.0;
    static double x1_tmp = 0.0, x2_tmp = 0.0;
    /* 100 Hz coefficients */
    static double a0 = 0.766000101841272, a1 = -1.734903205885821;
    static double b0 = 0.014857648981438, b1 = 0.016239246974013;
    x1 = h_eq * (1.0 + a1 - b1);
    x2 = h_eq;
    // Output
    y = x2;
    // State
    x1_tmp = -a0 * x2 + b0 * h;
    x2_tmp = x1 - a1 * x2 + b1 * h;
    // Update
    x1 = x1_tmp;
    x2 = x2_tmp;
    hf = y;

    altitute_hold_50_input.hf = &altitute_hold_50_hf_data_read;
    altitute_hold_50_input.h_c = &altitute_hold_50_h_c_data_read;
    altitute_hold_50_output.vz_c = &altitute_hold_50_Vz_c_data_write;
    /* Execute the altitute_hold function once. To do this, we need to manually do the READ and WRITE of labels.*/
    memcpy((void*)altitute_hold_50_input.hf, hf_label.pxData, hf_label.uSize);
    memcpy((void*)altitute_hold_50_input.h_c, h_c_label.pxData, h_c_label.uSize);
    vAltitute_hold_50_job();
    memcpy(vzf_label.pxData, (void*)altitute_hold_50_output.vz_c, vzf_label.uSize);
}
/*-----------------------------------------------------------*/

// void print_inmemory_sample() {
//     int i;
//     printf("# Found <%lu> samples in memory.\n", sample_instant);
// #ifdef PRINT_FORGNUPLOT
//     for (i = 0; i < sample_instant; ++i) {
//         printf(" %3.4f ", sample[SPL_T][i]);
//         printf(" "FMTFLOAT " " FMTFLOAT " " FMTFLOAT " " FMTFLOAT " " FMTFLOAT " ",
//                 sample[SPL_VA][i],
//                 sample[SPL_AZ][i],
//                 sample[SPL_Q][i],
//                 sample[SPL_VZ][i],
//                 sample[SPL_H][i]);
//         printf(" "FMTFLOAT" ", sample[SPL_DELTA_TH_C][i]);
//         printf(" "FMTFLOAT" ", sample[SPL_DELTA_E_C][i]);
//         printf("\n");
//     }
// #else
//     for (i = 0; i < sample_instant; ++i) {
//         printf("%3.4f ", sample[SPL_T][i]);
//         printf(", "FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", ",
//                 sample[SPL_VA][i],
//                 sample[SPL_AZ][i],
//                 sample[SPL_Q][i],
//                 sample[SPL_VZ][i],
//                 sample[SPL_H][i]);
//         printf(", "FMTFLOAT"", sample[SPL_DELTA_TH_C][i]);
//         printf(", "FMTFLOAT"", sample[SPL_DELTA_E_C][i]);
//         printf("\n");
//     }
// #endif
// }
/*-----------------------------------------------------------*/

void print_simulator_outs_t(AircraftDynamicsOutput *outputs) {
#ifndef NO_PRINT
#ifdef PRINT_FORGNUPLOT
    printf(" %3.4f ", sample[SPL_T][sample_instant]);
    printf(" "FMTFLOAT " " FMTFLOAT " " FMTFLOAT " " FMTFLOAT " " FMTFLOAT " ",
            outputs->va,
            outputs->az,
            outputs->q,
            outputs->vz,
            outputs->h);
    printf(" "FMTFLOAT" ", sample[SPL_DELTA_TH_C][sample_instant - 1]);
    printf(" "FMTFLOAT" ", sample[SPL_DELTA_E_C][sample_instant - 1]);
    printf("\n");
#else
    printf("%3.4f", sample[SPL_T][sample_instant]);
    printf(", "FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", " FMTFLOAT ", ",
            outputs->va,
            outputs->az,
            outputs->q,
            outputs->vz,
            outputs->h);

    if (NBMAX_SAMPLE == 2) {
        /* When keeping only two records, the previous record is either stored in index 0 or 1. */
        if (sample_instant == 0) {
            printf(""FMTFLOAT"", sample[SPL_DELTA_TH_C][1]);
            printf(", "FMTFLOAT"", sample[SPL_DELTA_E_C][1]);
        } else {
            printf(""FMTFLOAT"", sample[SPL_DELTA_TH_C][0]);
            printf(", "FMTFLOAT"", sample[SPL_DELTA_E_C][0]);
        }
    } else {
        printf(""FMTFLOAT"", sample[SPL_DELTA_TH_C][sample_instant - 1]);
        printf(", "FMTFLOAT"", sample[SPL_DELTA_E_C][sample_instant - 1]);
    }

    printf("\n");
#endif
#endif
#ifdef INMEMORY_SAMPLE
    sample[SPL_VA][sample_instant] = outputs->va;
    sample[SPL_AZ][sample_instant] = outputs->az;
    sample[SPL_Q][sample_instant] = outputs->q;
    sample[SPL_VZ][sample_instant] = outputs->vz;
    sample[SPL_H][sample_instant] = outputs->h;
#endif
}
/*-----------------------------------------------------------*/

void StopCaseStudy(void) {
    /************************************************************
     * This function is called once NB_STEPS have been computed.
     * With the default setting of 30000 steps, the case-study
     * executes for 10 minutes.
     ************************************************************/

    /* All LET tasks are stoped by deleting them. */
    vLetTaskDelete(&h_filter_100);
    vLetTaskDelete(&az_filter_100);
    vLetTaskDelete(&vz_filter_100);
    vLetTaskDelete(&q_filter_100);
    vLetTaskDelete(&va_filter_100);
    vLetTaskDelete(&va_control_50);
    vLetTaskDelete(&altitute_hold_50);
    vLetTaskDelete(&vz_control_200);
    vLetTaskDelete(&engine);
    vLetTaskDelete(&elevator);
    vLetTaskDelete(&aircraft_dynamics);

    /* Turn on the on-board LED to indicate that the execution is finished. */
    gpio_put(PICO_DEFAULT_LED_PIN, true);
}
/*-----------------------------------------------------------*/

void PrintAllLabels(void) {
    printf("label_h = "FMTFLOAT"\r\n",*((double*)h_label.pxData));
    printf("label_az = "FMTFLOAT"\r\n",*((double*)az_label.pxData));
    printf("label_Vz = "FMTFLOAT"\r\n",*((double*)vz_label.pxData));
    printf("label_q = "FMTFLOAT"\r\n",*((double*)q_label.pxData));
    printf("label_Va = "FMTFLOAT"\r\n",*((double*)va_label.pxData));
    printf("label_hf = "FMTFLOAT"\r\n",*((double*)hf_label.pxData));
    printf("label_azf = "FMTFLOAT"\r\n",*((double*)azf_label.pxData));
    printf("label_Vzf = "FMTFLOAT"\r\n",*((double*)vzf_label.pxData));
    printf("label_qf = "FMTFLOAT"\r\n",*((double*)qf_label.pxData));
    printf("label_Vaf = "FMTFLOAT"\r\n",*((double*)vaf_label.pxData));
    printf("label_Vz_c = "FMTFLOAT"\r\n",*((double*)vz_c_label.pxData));
    printf("label_h_c = "FMTFLOAT"\r\n",*((double*)h_c_label.pxData));
    printf("label_Va_c = "FMTFLOAT"\r\n",*((double*)va_c_label.pxData));
    printf("label_delta_thc = "FMTFLOAT"\r\n",*((double*)delta_thc_label.pxData));
    printf("label_delta_ec = "FMTFLOAT"\r\n",*((double*)delta_ec_label.pxData));
    printf("label_T = "FMTFLOAT"\r\n",*((double*)t_label.pxData));
    printf("label_delta_e = "FMTFLOAT"\r\n",*((double*)delta_e_label.pxData));
}
/*-----------------------------------------------------------*/

