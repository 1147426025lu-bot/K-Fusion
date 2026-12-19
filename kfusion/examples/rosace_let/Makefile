obj-m += kf_rosace.o
KDIR ?= /lib/modules/$(shell uname -r)/build
all: runner
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules
runner: run.c jobs.c.inc app.h exchange.h trace_abi.h
	gcc -O2 -fno-strict-aliasing -Wall -Wno-unused-variable -Wno-unused-but-set-variable -o runner run.c -lm -pthread

