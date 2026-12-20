obj-m += kf_rosace.o
KDIR ?= /lib/modules/$(shell uname -r)/build
all: runner
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules
runner: run.c jobs.c.inc app.h host_abi.h exchange.h trace_abi.h
	gcc -O2 -fno-strict-aliasing -Wall -Wno-unused-variable -Wno-unused-but-set-variable -o runner run.c -lm -pthread

host-abi-test: test_host_abi.c host_abi.h exchange.h
	gcc -O2 -Wall -Wextra -o $@ test_host_abi.c

