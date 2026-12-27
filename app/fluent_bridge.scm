;;; ==========================================================================
;;; fluent_bridge.scm - MeshKit AI Auto-Bridge Agent for ANSYS Fluent 22.1
;;; ==========================================================================
;;; Runs inside Fluent Cortex on the Qt UI thread via (cx-add-timer),
;;; completely non-blocking and idempotent.
;;;
;;; Auto-start: loaded automatically by %USERPROFILE%\.fluent on every
;;; Fluent startup (including Workbench-launched Fluent).
;;; Manual connect (for already-open Fluent):
;;;   (load "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/fluent_bridge.scm")
;;; ==========================================================================

(define *meshkit-fl-version* "2026-12-22.40")
(define *meshkit-fl-root* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit")
(define *meshkit-fl-self* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/fluent_bridge.scm")
(define *meshkit-fl-ipc* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/ipc")
(define *meshkit-fl-state* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/ipc/fluent_state.json")
(define *meshkit-fl-cmd* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/ipc/fluent_cmd.scm")
(define *meshkit-fl-res* "C:/Users/qiyuqiang/.gemini/antigravity/scratch/meshkit/app/ipc/fluent_res.json")

;; Cancel any prior timer cleanly before redefining state globals (top-level defines only)
(if (symbol-bound? '*meshkit-fl-timer* (the-environment))
  (if *meshkit-fl-timer*
    (err-protect (cx-remove-timer *meshkit-fl-timer*))))

(define *meshkit-fl-timer* #f)
(define *meshkit-fl-busy* #f)
(define *meshkit-fl-tick* 0)
(define *meshkit-fl-mtime* 0)

;; Safe JSON string escaper (uses char->integer + integer->char; zero backslash-reader ambiguity)
(define *meshkit-fl-bs* (make-string 1 (integer->char 92)))
(define *meshkit-fl-dq* (make-string 1 (integer->char 34)))

(define (meshkit-fl-esc s)
  (let* ((str (cond
                ((string? s) s)
                ((symbol? s) (symbol->string s))
                ((number? s) (number->string s))
                ((boolean? s) (if s "true" "false"))
                (else "")))
         (n (string-length str)))
    (let loop ((i 0) (acc *meshkit-fl-dq*))
      (if (>= i n)
        (string-append acc *meshkit-fl-dq*)
        (let* ((ch (string-ref str i))
               (code (char->integer ch)))
          (loop (+ i 1)
                (string-append acc
                  (cond
                    ((= code 92) (string-append *meshkit-fl-bs* *meshkit-fl-bs*))
                    ((= code 34) (string-append *meshkit-fl-bs* *meshkit-fl-dq*))
                    ((= code 10) (string-append *meshkit-fl-bs* "n"))
                    ((= code 13) "")
                    ((= code 9) " ")
                    ((< code 32) " ")
                    (else (make-string 1 ch))))))))))

;; Safe string join
(define (meshkit-fl-join lst sep)
  (if (null? lst)
    ""
    (let loop ((rest (cdr lst)) (acc (car lst)))
      (if (null? rest)
        acc
        (loop (cdr rest) (string-append acc sep (car rest)))))))

;; Safe boolean predicate -> JSON "true" / "false" (1-arg err-protect only!)
(define (meshkit-fl-bool-str thunk)
  (let ((ok #f))
    (err-protect (set! ok (thunk)))
    (if ok "true" "false")))

;; Safe grid-valid? check
(define (meshkit-fl-grid-ok?)
  (let ((ok #f))
    (err-protect (set! ok (grid-valid?)))
    (if ok #t #f)))

;; Safe file modification time integer
(define (meshkit-fl-mtime-now)
  (let ((mt 0))
    (err-protect (set! mt (file-modification-time *meshkit-fl-self*)))
    (if (number? mt) mt 0)))

;; Safe read of live Fluent mesh zones: returns JSON array string
;; Note: (get-all-threads) returns thread objects; use (thread-id th), (thread-name th), (thread-type th)
(define (meshkit-fl-zones-json)
  (let ((items '()))
    (err-protect
      (if (meshkit-fl-grid-ok?)
        (for-each
          (lambda (th)
            (err-protect
              (let ((tid (if (number? th) th (thread-id th)))
                    (nm (thread-name th))
                    (tp (thread-type th)))
                (if (and (number? tid) nm tp)
                  (set! items
                    (cons (string-append "{\"id\":" (number->string tid)
                                         ",\"name\":" (meshkit-fl-esc nm)
                                         ",\"type\":" (meshkit-fl-esc tp) "}")
                          items))))))
          (get-all-threads))))
    (string-append "[" (meshkit-fl-join (reverse items) ",") "]")))

;; Safe rpgetvar -> JSON string
(define (meshkit-fl-rp-str sym)
  (let ((val ""))
    (err-protect
      (let ((v (rpgetvar sym)))
        (set! val (format #f "~a" v))))
    (meshkit-fl-esc val)))

;; Safe write string to file (always closes port)
(define (meshkit-fl-write-file path text)
  (let ((p #f))
    (err-protect
      (begin
        (set! p (open-output-file path))
        (display text p)))
    (if p
      (err-protect (close-output-port p)))))

;; Write heartbeat state JSON
(define (meshkit-fl-write-state)
  (err-protect
    (let* ((mv (meshkit-fl-bool-str (lambda () (grid-valid?))))
           (cv (meshkit-fl-bool-str (lambda () (case-valid?))))
           (dv (meshkit-fl-bool-str (lambda () (data-valid?))))
           (zjson (meshkit-fl-zones-json))
           (grav (meshkit-fl-rp-str 'gravity?))
           (gvec (let ((gv ""))
                   (err-protect
                     (set! gv (format #f "(~a ~a ~a)" (rpgetvar 'gravity/x) (rpgetvar 'gravity/y) (rpgetvar 'gravity/z))))
                   (meshkit-fl-esc gv)))
           (spec (meshkit-fl-esc (if (let ((r #f)) (err-protect (set! r (rp-spe?))) r) "#t" "#f")))
           (unstd (meshkit-fl-rp-str 'rp-unsteady?))
           (sjson (let ((snames '()))
                    (err-protect (set! snames (meshkit-fl-str-list (inquire-surface-names))))
                    (string-append "[" (meshkit-fl-join (map meshkit-fl-esc snames) ",") "]")))
           (rjson (let ((rnames '()))
                    (err-protect (set! rnames (meshkit-fl-str-list (get-all-report-defn-names))))
                    (string-append "[" (meshkit-fl-join (map meshkit-fl-esc rnames) ",") "]")))
           (payload
             (string-append
               "{\"alive\":true"
               ",\"version\":" (meshkit-fl-esc *meshkit-fl-version*)
               ",\"tick\":" (number->string *meshkit-fl-tick*)
               ",\"mesh_valid\":" mv
               ",\"case_valid\":" cv
               ",\"data_valid\":" dv
               ",\"gravity_on\":" grav
               ",\"gravity_vec\":" gvec
               ",\"species_on\":" spec
               ",\"unsteady\":" unstd
               ",\"zones\":" zjson
               ",\"surfaces\":" sjson
               ",\"reports\":" rjson
               "}")))
      (meshkit-fl-write-file *meshkit-fl-state* payload))))

;; Write command execution result JSON
(define (meshkit-fl-write-res seq ok-flag done-cnt fail-cnt failed-list note)
  (err-protect
    (let* ((mv (meshkit-fl-bool-str (lambda () (grid-valid?))))
           (zjson (meshkit-fl-zones-json))
           (fjson (string-append "[" (meshkit-fl-join (map meshkit-fl-esc failed-list) ",") "]"))
           (payload
             (string-append
               "{\"ok\":" (if ok-flag "true" "false")
               ",\"seq\":" (meshkit-fl-esc seq)
               ",\"version\":" (meshkit-fl-esc *meshkit-fl-version*)
               ",\"done\":" (number->string done-cnt)
               ",\"failed\":" (number->string fail-cnt)
               ",\"failed_cmds\":" fjson
               ",\"note\":" (meshkit-fl-esc note)
               ",\"mesh_valid\":" mv
               ",\"zones\":" zjson
               "}")))
      (meshkit-fl-write-file *meshkit-fl-res* payload))))

;; Safe list-of-symbols/strings -> list of strings
(define (meshkit-fl-str-list lst)
  (if (pair? lst)
    (map (lambda (x) (format #f "~a" x)) lst)
    '()))

;; Idempotent delete for surface (only issues TUI delete if surface actually exists)
(define (meshkit-fl-del-surf sname)
  (err-protect
    (let ((names (meshkit-fl-str-list (inquire-surface-names))))
      (if (member sname names)
        (ti-menu-load-string (string-append "/surface/delete-surface " sname)))))
  #t)

;; Idempotent delete for report-definition & paired report-plot
(define (meshkit-fl-del-rep rdname rpname)
  (err-protect
    (let ((rds (meshkit-fl-str-list (get-all-report-defn-names))))
      (if (member rdname rds)
        (begin
          (if (and (string? rpname) (> (string-length rpname) 0))
            (err-protect (ti-menu-load-string (string-append "/solve/report-plots/delete " rpname))))
          (err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " rdname)))))))
  #t)

;; Execute one TUI or Scheme command string safely
(define (meshkit-fl-exec-one cmd)
  (let ((ok-one #f))
    (if (= (char->integer (string-ref cmd 0)) 40)
      ;; Scheme expression starting with '(' e.g. (rpsetvar ...)
      (err-protect
        (begin
          (eval (with-input-from-string cmd (lambda () (read))) user-initial-environment)
          (set! ok-one #t)))
      ;; Standard Fluent TUI command e.g. /mesh/check
      (err-protect
        (let ((r (ti-menu-load-string cmd)))
          (if r (set! ok-one #t)))))
    ok-one))

;; Helper called by generated fluent_cmd.scm: runs a list of TUI commands safely
(define (meshkit-fl-run-commands seq cmd-list)
  (let ((done 0)
        (failed 0)
        (failed-cmds '()))
    (for-each
      (lambda (cmd)
        (if (and (string? cmd) (> (string-length cmd) 0))
          (if (meshkit-fl-exec-one cmd)
            (set! done (+ done 1))
            (begin
              (set! failed (+ failed 1))
              (set! failed-cmds (cons cmd failed-cmds))))))
      cmd-list)
    (meshkit-fl-write-state)
    (meshkit-fl-write-res
      seq
      (= failed 0)
      done
      failed
      (reverse failed-cmds)
      (if (= failed 0) "all commands applied" "some commands failed"))))

;; Main 1-second non-blocking UI timer tick (removes self before work, re-arms after)
(define (meshkit-fl-poll)
  (if *meshkit-fl-timer*
    (begin
      (err-protect (cx-remove-timer *meshkit-fl-timer*))
      (set! *meshkit-fl-timer* #f)))

  (if (not *meshkit-fl-busy*)
    (begin
      (set! *meshkit-fl-busy* #t)
      (set! *meshkit-fl-tick* (+ *meshkit-fl-tick* 1))
      (let ((reloaded #f))
        (err-protect
          (begin
            ;; Heartbeat every 2 ticks (~2 seconds) - no auto-reload inside timer to prevent dual timers
            (if (= (remainder *meshkit-fl-tick* 2) 0)
              (meshkit-fl-write-state))

            ;; Poll for incoming command script: read & remove trigger BEFORE executing
            (if (file-exists? *meshkit-fl-cmd*)
              (let ((expr #f)
                    (read-ok #f)
                    (run-ok #f))
                (err-protect
                  (let ((ip (open-input-file *meshkit-fl-cmd*)))
                    (set! expr (read ip))
                    (close-input-port ip)
                    (set! read-ok #t)))
                (if (file-exists? *meshkit-fl-cmd*)
                  (err-protect (remove-file *meshkit-fl-cmd*)))
                (if read-ok
                  (err-protect
                    (begin
                      (eval expr user-initial-environment)
                      (set! run-ok #t))))
                (if (not run-ok)
                  (meshkit-fl-write-res "err" #f 0 1 '("load fluent_cmd.scm failed") "scheme load error"))))))
        (if (not reloaded)
          (set! *meshkit-fl-busy* #f)))))

  ;; Re-arm timer for next 1 second if not replaced by reload
  (if (not *meshkit-fl-timer*)
    (err-protect
      (set! *meshkit-fl-timer* (cx-add-timer 1000 meshkit-fl-poll)))))

;; Start / restart bridge cleanly (idempotent)
(define (meshkit-fl-start)
  (if *meshkit-fl-timer*
    (begin
      (err-protect (cx-remove-timer *meshkit-fl-timer*))
      (set! *meshkit-fl-timer* #f)))
  (set! *meshkit-fl-busy* #f)
  (set! *meshkit-fl-tick* 0)
  (set! *meshkit-fl-mtime* (meshkit-fl-mtime-now))
  (meshkit-fl-write-state)
  (set! *meshkit-fl-timer* (cx-add-timer 1000 meshkit-fl-poll))
  (display (string-append "\n[MeshKit Fluent Bridge] Started v" *meshkit-fl-version* " (auto-polling every 1s)\n"))
  #t)

(meshkit-fl-start)
