/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef LIFEWORLD_NATIVE_DEVICE_IO_H
#define LIFEWORLD_NATIVE_DEVICE_IO_H
#include <stdint.h>
#include <usfstl/schedctrl.h>
void native_io_init(struct usfstl_sched_ctrl *controller, const char *path, unsigned identity);
void native_io_exit(int status) __attribute__((noreturn));
void native_io_operation(const char *operation, const char *identity);
#endif
