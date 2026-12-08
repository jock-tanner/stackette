; [pfp+imm16] and [ptos]: addresses in the parameter stack space. Expect
; ABCDEFGH, then silence. A check that fails stops the program with its letter
; missing. (RAM at 0x5000..; PFP is 0xf000 here)
;
; The system's data page 6 is mapped to the physical page 7, its parameter
; stack page 6 stays the physical page 6: the address 0x6000 means one word
; in the data space and another in the stack space.

start:  ld push, #7
        st [0xf16c], pop        ; data page 6 -> physical page 7

; A: [ptos] writes the stack space: st [ptos], nos (the value is NOS)
        ld push, #0x2222
        ld push, #0x6000
        st [ptos], nos
        st null, pop            ; the pointer
        st null, pop            ; the value
        ld push, #0x1111
        st [0x6000], pop        ; the data space: the physical page 7
        ld push, #0x6000
        ld tos, [ptos]
        sub tos, #0x2222
        st null, pop
        skip eq
        bra fail
        ld push, #65            ; 'A'
        st [0xf000], pop

; B: [0x6000] is the data space, and reads 0x1111; [tos] is also the data space
        ld push, [0x6000]
        sub tos, #0x1111
        st null, pop
        skip eq
        bra fail
        ld push, #0x6000
        ld tos, [tos]
        sub tos, #0x1111
        st null, pop
        skip eq
        bra fail
        ld push, #66            ; 'B'
        st [0xf000], pop

; C: [pfp+n]w: PFP + 0x7000 = 0x6000 (modulo 64K) in the stack space
        ld push, [pfp+28672]
        sub tos, #0x2222
        st null, pop
        skip eq
        bra fail
        ld push, #67            ; 'C'
        st [0xf000], pop

; D: a store through [pfp+n]w goes to the stack space only
        ld push, #0x3333
        st [pfp+28676]w, pop
        ld push, #0x6004
        ld tos, [ptos]
        sub tos, #0x3333
        st null, pop
        skip eq
        bra fail
        ld push, [0x6004]       ; the data space is not touched
        sub tos, #0x3333
        st null, pop
        skip ne
        bra fail
        ld push, #68            ; 'D'
        st [0xf000], pop

; E: a byte at an odd offset, and the sign extension of .bs
        ld push, #0x8000
        st [pfp+28678]w, pop    ; 0x6006: bytes 00 80
        ld.b push, [pfp+28679]  ; zero-extended
        sub tos, #0x80
        st null, pop
        skip eq
        bra fail
        ld.bs push, [pfp+28679] ; sign-extended
        sub tos, #0xff80
        st null, pop
        skip eq
        bra fail
        ld push, #0x6007
        ld.bs tos, [ptos]
        sub tos, #0xff80
        st null, pop
        skip eq
        bra fail
        ld push, #69            ; 'E'
        st [0xf000], pop

; F: swap and an ALU op with [pfp+n]w; the narrow form is chosen for a small
; even offset, the wide one explicitly
        ld push, #0x0102
        swap tos, [pfp+28672]
        sub tos, #0x2222        ; the old contents
        st null, pop
        skip eq
        bra fail
        ld push, #0x6000
        ld tos, [ptos]
        sub tos, #0x0102
        st null, pop
        skip eq
        bra fail
        ld push, #0x0100
        add tos, [pfp+28672]
        sub tos, #0x0202
        st null, pop
        skip eq
        bra fail
        ld push, #70            ; 'F'
        st [0xf000], pop

; G: a frame operand near PFP through the wide form: the same word as the
; narrow one
        ld push, #0x5a5a
        st [pfp-8]w, pop
        ld push, [pfp-8]
        sub tos, #0x5a5a
        st null, pop
        skip eq
        bra fail
        ld push, #71            ; 'G'
        st [0xf000], pop

; H: the stack is as it was
        ld push, sp
        sub tos, #0xf000
        st null, pop
        skip eq
        bra fail
        ld push, #72            ; 'H'
        st [0xf000], pop

stop:   bra stop
fail:   bra fail
