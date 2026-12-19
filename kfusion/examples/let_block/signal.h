// SPDX-License-Identifier: GPL-2.0
/* Unique tag and triangular waveform, an injected peak every 37 periods. */
static u16 point(unsigned int t,unsigned int k)
{
 u32 phase=(k/8+t*13+(k%8)*7)&255;
 if(k==0) return t;
 if(k==5 && (t%37)==3) return 30000;
 return (phase<128?phase:255-phase)*60;
}
static void check(u16 *p,unsigned int t,bool detect)
{
 unsigned int k;
 u16 peak=0;
 for(k=0;k<bytes/2;k++){
  u16 x=READ_ONCE(p[k]);
  peak=max(x,peak);
  if(x!=point(t,k)) bad++;
 }
 if(detect){checked++;hits+=peak>25000;}else slowchecks++;
}

static void detect(u16 *p,unsigned int t){ check(p,t,true); }
static void log_wave(u16 *p,unsigned int t){ check(p,t,false); }
