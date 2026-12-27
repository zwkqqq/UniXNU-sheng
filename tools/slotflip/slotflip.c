// slotflip — Qualcomm ABL A/B active-slot switcher for Android (root).
// Replicates UniXNU ShengSwitchActiveSlotAllLuns + SharkySlotCore.h bit-for-bit:
//   - scans every raw UFS LUN exposed as /dev/block/sd?
//   - validates primary GPT (header CRC + entry-array CRC) and backup GPT header
//   - swaps PartitionTypeGUID of paired <name>_a/<name>_b entries, sets attributes
//     TargetSlot=0x7F, OldSlot=0x7A, recomputes CRCs, writes back + fsync
//
// Usage: slotflip status | slotflip a | slotflip b  [device...]
// (with no device args, scans /dev/block/sd[a-z])
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <dirent.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <linux/fs.h>

#include "SharkySlotCore.h"

#define SEC_SIZE        4096u
#define MAX_ENTRY_BYTES ((size_t)SHARKY_GPT_MAX_ENTRIES * SHARKY_GPT_ENTRY_SIZE)

static int
ReadAt (int Fd, void *Buf, size_t Len, uint64_t Off)
{
  size_t Done = 0;
  while (Done < Len) {
    ssize_t R = pread (Fd, (char *)Buf + Done, Len - Done, (off_t)(Off + Done));
    if (R < 0) {
      if (errno == EINTR) {
        continue;
      }
      return -1;
    }
    if (R == 0) {
      return -1;
    }
    Done += (size_t)R;
  }
  return 0;
}

static int
WriteAt (int Fd, const void *Buf, size_t Len, uint64_t Off)
{
  size_t Done = 0;
  while (Done < Len) {
    ssize_t R = pwrite (Fd, (const char *)Buf + Done, Len - Done, (off_t)(Off + Done));
    if (R < 0) {
      if (errno == EINTR) {
        continue;
      }
      return -1;
    }
    if (R == 0) {
      return -1;
    }
    Done += (size_t)R;
  }
  return 0;
}

static const char *
SlotName (SHARKY_SLOT S)
{
  return (S == SharkySlotA) ? "A" : (S == SharkySlotB) ? "B" : "?";
}

static uint32_t
GetLastBlock (int Fd, uint64_t *OutBlocks)
{
  uint64_t Bytes = 0;
  if (ioctl (Fd, BLKGETSIZE64, &Bytes) != 0 || Bytes == 0) {
    struct stat St;
    if (fstat (Fd, &St) != 0 || St.st_size <= 0) {
      return 0;
    }
    Bytes = (uint64_t)St.st_size;
  }
  if (Bytes < SEC_SIZE) {
    return 0;
  }
  *OutBlocks = Bytes / SEC_SIZE;
  return 1;
}

static void
PrintBootState (int Fd, uint8_t *Prim, uint8_t *Entries, uint32_t Npe)
{
  SHARKY_GPT_BOOT_INFO A, B;
  if (!SharkyFindBootAbEntries (Entries, Npe, &A, &B)) {
    return;
  }
  SHARKY_SLOT Act = SharkyDetectActiveSlot (A.Attributes, B.Attributes);
  printf ("    boot_a attr=0x%016llx  boot_b attr=0x%016llx  active=%s\n",
          (unsigned long long)A.Attributes, (unsigned long long)B.Attributes,
          SlotName (Act));
}

/* Returns 1 if the GPT on this device was parsed. *OutModified gets changed entries. */
static int
ProcessDevice (const char *Path, int WriteMode, SHARKY_SLOT Target, int Quiet)
{
  struct stat St;
  int Fd = open (Path, WriteMode ? O_RDWR : O_RDONLY);
  if (Fd < 0) {
    printf ("%s: open failed: %s\n", Path, strerror (errno));
    return 0;
  }
  if (fstat (Fd, &St) != 0) {
    printf ("%s: fstat failed: %s\n", Path, strerror (errno));
    close (Fd);
    return 0;
  }
  int IsBlk = S_ISBLK (St.st_mode);
  int IsReg = S_ISREG (St.st_mode);
  if (!IsBlk && !(IsReg && getenv ("SLOTFLIP_TEST") != NULL)) {
    close (Fd);
    return 0;
  }
  if (IsBlk) {
    int Ssz = 0;
    if (ioctl (Fd, BLKSSZGET, &Ssz) == 0 && Ssz != (int)SEC_SIZE) {
      if (!Quiet) {
        printf ("%s: logical sector size %d != 4096, skipping (matches UEFI LUN filter)\n", Path, Ssz);
      }
      close (Fd);
      return 0;
    }
  }

  uint64_t Blocks = 0;
  if (!GetLastBlock (Fd, &Blocks)) {
    printf ("%s: cannot determine size\n", Path);
    close (Fd);
    return 0;
  }
  uint64_t LastBlock = Blocks - 1;

  uint8_t *Prim     = calloc (1, SEC_SIZE);
  uint8_t *Bak      = calloc (1, SEC_SIZE);
  uint8_t *BakEnt   = calloc (1, MAX_ENTRY_BYTES);
  uint8_t *Entries  = calloc (1, MAX_ENTRY_BYTES);
  if (!Prim || !Bak || !BakEnt || !Entries) {
    printf ("%s: out of memory\n", Path);
    goto out;
  }

  if (ReadAt (Fd, Prim, SEC_SIZE, 1ULL * SEC_SIZE) != 0) {
    if (!Quiet) {
      printf ("%s: no GPT header at LBA 1\n", Path);
    }
    goto out;
  }
  uint32_t Hsz = 0, Npe = 0;
  uint64_t AltLba = 0, Pelba = 0;
  if (!SharkyValidateGptPrimary (Prim, NULL, &Hsz, &Npe, &AltLba, &Pelba)) {
    if (!Quiet) {
      printf ("%s: no valid primary GPT\n", Path);
    }
    goto out;
  }
  uint64_t EntryBlocks = (((uint64_t)Npe * SHARKY_GPT_ENTRY_SIZE) + (SEC_SIZE - 1ULL)) / SEC_SIZE;
  size_t   EntryBytes  = (size_t)(EntryBlocks * SEC_SIZE);
  if (Pelba < 2ULL || Pelba + EntryBlocks > LastBlock || EntryBytes > MAX_ENTRY_BYTES) {
    printf ("%s: GPT entry array out of range (pelba=%llu blocks=%llu npe=%u)\n",
            Path, (unsigned long long)Pelba, (unsigned long long)EntryBlocks, Npe);
    goto out;
  }
  if (ReadAt (Fd, Entries, EntryBytes, Pelba * SEC_SIZE) != 0) {
    printf ("%s: read entries failed: %s\n", Path, strerror (errno));
    goto out;
  }
  if (!SharkyValidateGptPrimary (Prim, Entries, &Hsz, &Npe, &AltLba, &Pelba)) {
    printf ("%s: primary GPT entry-array CRC mismatch; refusing\n", Path);
    goto out;
  }

  int      BakValid  = 0;
  uint64_t BakPelba  = 0;
  if (AltLba > Pelba + EntryBlocks && AltLba <= LastBlock &&
      ReadAt (Fd, Bak, SEC_SIZE, AltLba * SEC_SIZE) == 0 &&
      SharkyValidateGptBackup (Bak, AltLba, Pelba, EntryBlocks, Npe, &BakPelba)) {
    if (BakPelba >= Pelba + EntryBlocks && BakPelba + EntryBlocks <= AltLba &&
        ReadAt (Fd, BakEnt, EntryBytes, BakPelba * SEC_SIZE) == 0) {
      uint32_t OldPecrc = SharkyReadLe32 (Prim + 88u);
      if (SharkyCrc32 (BakEnt, (sharky_usize)Npe * SHARKY_GPT_ENTRY_SIZE) == OldPecrc) {
        BakValid = 1;
      } else {
        printf ("%s: backup entries CRC mismatch; backup will be left untouched\n", Path);
      }
    }
  }

  if (!Quiet || WriteMode) {
    printf ("%s: GPT ok npe=%u alt_lba=%llu bak=%s\n", Path, Npe,
            (unsigned long long)AltLba, BakValid ? "valid" : "unusable");
    PrintBootState (Fd, Prim, Entries, Npe);
  }

  if (!WriteMode) {
    close (Fd);
    free (Prim); free (Bak); free (BakEnt); free (Entries);
    return 1;
  }

  if (Target != SharkySlotA && Target != SharkySlotB) {
    close (Fd);
    free (Prim); free (Bak); free (BakEnt); free (Entries);
    return 1;
  }

  uint32_t Modified = SharkySwitchGptLunSlotInPlace (Prim, Entries, Npe, BakValid ? Bak : NULL, Target);
  if (Modified == 0) {
    printf ("%s: no A/B entries on this LUN\n", Path);
    close (Fd);
    free (Prim); free (Bak); free (BakEnt); free (Entries);
    return 1;
  }

  int Err = 0;
  if (WriteAt (Fd, Entries, EntryBytes, Pelba * SEC_SIZE) != 0) Err = 1;
  if (!Err && WriteAt (Fd, Prim, SEC_SIZE, 1ULL * SEC_SIZE) != 0) Err = 2;
  if (!Err && BakValid) {
    if (WriteAt (Fd, Entries, EntryBytes, BakPelba * SEC_SIZE) != 0) Err = 3;
    else if (WriteAt (Fd, Bak, SEC_SIZE, AltLba * SEC_SIZE) != 0) Err = 4;
  }
  if (Err) {
    printf ("%s: WRITE FAILED at step %d: %s\n", Path, Err, strerror (errno));
    close (Fd);
    free (Prim); free (Bak); free (BakEnt); free (Entries);
    return 0;
  }
  fsync (Fd);

  /* Read back and verify. */
  uint8_t *VPrim = calloc (1, SEC_SIZE);
  uint8_t *VEnt  = calloc (1, MAX_ENTRY_BYTES);
  if (VPrim && VEnt &&
      ReadAt (Fd, VPrim, SEC_SIZE, 1ULL * SEC_SIZE) == 0 &&
      ReadAt (Fd, VEnt, EntryBytes, Pelba * SEC_SIZE) == 0) {
    uint32_t VH = 0, VN = 0;
    uint64_t VA = 0, VP = 0;
    if (SharkyValidateGptPrimary (VPrim, VEnt, &VH, &VN, &VA, &VP)) {
      printf ("%s: switched %u entries -> target slot %s (verify ok)\n",
              Path, Modified, SlotName (Target));
      PrintBootState (Fd, VPrim, VEnt, VN);
    } else {
      printf ("%s: WARNING verify failed after write!\n", Path);
    }
  }
  free (VPrim); free (VEnt);
  close (Fd);
  free (Prim); free (Bak); free (BakEnt); free (Entries);
  return 1;

out:
  if (Prim) free (Prim);
  if (Bak) free (Bak);
  if (BakEnt) free (BakEnt);
  if (Entries) free (Entries);
  close (Fd);
  return 0;
}

static int
CmpStr (const void *A, const void *B)
{
  return strcmp (*(const char *const *)A, *(const char *const *)B);
}

int
main (int argc, char **argv)
{
  if (argc < 2) {
    fprintf (stderr, "usage: %s status|a|b [device...]\n", argv[0]);
    return 2;
  }
  int WriteMode = 0;
  SHARKY_SLOT Target = SharkySlotNone;
  if (strcmp (argv[1], "status") == 0) {
    WriteMode = 0;
  } else if (strcmp (argv[1], "a") == 0) {
    WriteMode = 1; Target = SharkySlotA;
  } else if (strcmp (argv[1], "b") == 0) {
    WriteMode = 1; Target = SharkySlotB;
  } else {
    fprintf (stderr, "unknown mode: %s\n", argv[1]);
    return 2;
  }

  char *Paths[64];
  int   Count = 0;
  if (argc > 2) {
    for (int i = 2; i < argc && Count < 64; i++) {
      Paths[Count++] = argv[i];
    }
  } else {
    DIR *D = opendir ("/dev/block");
    struct dirent *E;
    if (!D) {
      fprintf (stderr, "cannot open /dev/block: %s\n", strerror (errno));
      return 1;
    }
    while ((E = readdir (D)) != NULL && Count < 64) {
      const char *N = E->d_name;
      if (strlen (N) == 3 && N[0] == 's' && N[1] == 'd' && N[2] >= 'a' && N[2] <= 'z') {
        if (E->d_type != DT_BLK && E->d_type != DT_LNK && E->d_type != DT_UNKNOWN) {
          continue;
        }
        char Buf[64];
        snprintf (Buf, sizeof (Buf), "/dev/block/%s", N);
        Paths[Count++] = strdup (Buf);
      }
    }
    closedir (D);
    qsort (Paths, Count, sizeof (Paths[0]), CmpStr);
  }

  printf ("slotflip: mode=%s target=%s devices=%d\n",
          WriteMode ? "write" : "status", SlotName (Target), Count);
  int Parsed = 0;
  for (int i = 0; i < Count; i++) {
    if (Paths[i] == NULL) continue;
    Parsed += ProcessDevice (Paths[i], WriteMode, Target, 0);
  }
  printf ("slotflip: done, %d GPT device(s) processed\n", Parsed);

  if (argc <= 2) {
    for (int i = 0; i < Count; i++) free (Paths[i]);
  }
  return 0;
}
