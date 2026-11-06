/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_DEMO_FAULTS_H_
#define APP_DEMO_FAULTS_H_

/*
 * Simulated faults for the demo: the errors and warnings a sensor tag in the field would
 * log, fired at random, about every CONFIG_APP_DEMO_FAULT_PERIOD_MIN minutes. The board
 * has no sensor, so these stand in for real ones to show log delivery end to end.
 */
void demo_faults_init(void);

/* Fire one at random now (button 2). */
void demo_faults_trigger(void);

#endif /* APP_DEMO_FAULTS_H_ */
