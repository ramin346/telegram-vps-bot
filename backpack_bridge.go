// Compiled beside BackPack's main.go at the revision pinned in backpack.py.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	bp "github.com/backpack/backpack/internal/manage"
)

type hermesRequest struct {
	Op, Name, Link, Model, Host, Peer string
	Hosts, Only                       []string
}

func hermesSend(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		os.Exit(2)
	}
	fmt.Println("HERMES:", string(b))
}

func init() {
	if len(os.Args) != 2 || os.Args[1] != "hermes-json" {
		return
	}
	var q hermesRequest
	if json.NewDecoder(os.Stdin).Decode(&q) != nil || !hermesRun(q) {
		os.Exit(1)
	}
	os.Exit(0)
}

func hermesRun(q hermesRequest) bool {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	const ports = "15621,29985,27036"
	switch q.Op {
	case "list":
		var ids []string
		for _, c := range bp.ConnTestTransports(true) {
			ids = append(ids, c.ID)
		}
		hermesSend(ids)
	case "test":
		if len(q.Only) == 0 {
			return false
		}
		suite, link, err := bp.StartConnTestSuite(bp.ConnTestOptions{
			Context: ctx, Direct: true, Preset: bp.PresetTurbo, Only: q.Only, Gaming: false,
		}, q.Hosts)
		if err != nil {
			return false
		}
		defer suite.Close()
		hermesSend(link)
		paths := suite.Run(ctx, func([]bp.ConnTestPath) {})
		if ctx.Err() != nil {
			return false
		}
		best := bp.ConnTestSuiteBest(paths)
		hermesSend([]any{best.Transport, best.Host, best.Mbps, best.RTTms})
	case "join":
		_, _, err := bp.RunConnTestKharej(ctx, q.Link, io.Discard, nil)
		if err != nil {
			return false
		}
		hermesSend(true)
	case "create":
		kind, tr, ok := strings.Cut(q.Model, "/")
		if !ok {
			return false
		}
		var active bool
		var err error
		switch kind {
		case "reverse":
			tr, stripe := strings.CutSuffix(tr, "+stripe")
			tune := bp.PresetTune(bp.PresetTurbo, "server", tr)
			if stripe {
				tune.Speed = "stripe"
			}
			_, active, err = bp.CreateTunnel(bp.NewTunnel{
				Role: "server", Transport: tr, Name: q.Name, TunnelPort: strconv.Itoa(bp.SuggestPort()),
				KharejDial: q.Host, IPv6: strings.Contains(q.Host, ":"), Token: bp.NewToken(),
				Ports: ports, Preset: bp.PresetTurbo, Tune: &tune,
			})
		case "direct":
			tr, fec := strings.CutSuffix(tr, "+fec")
			_, active, err = bp.CreateDirectTunnel(bp.NewDirectTunnel{
				Side: "iran", Carrier: tr, Name: q.Name, Token: bp.NewToken(), FEC: fec,
				IranAddr: q.Host, PeerAddr: q.Peer, TunnelPort: bp.SuggestDirectPort(),
				Ports: ports, Preset: bp.PresetTurbo,
			})
		default:
			return false
		}
		if err != nil || !active {
			return false
		}
		info, err := bp.SetupLinkFor(q.Name, q.Host)
		if err != nil || info.For != "kharej" || info.Link == "" {
			return false
		}
		hermesSend(info.Link)
	case "apply":
		if _, exists := bp.Find(q.Name); exists {
			return false
		}
		result, err := bp.ApplySetupLink(q.Link, bp.LinkApplyOptions{Name: q.Name})
		if err != nil || !result.Active {
			return false
		}
		hermesSend(true)
	case "health":
		up, _ := bp.AwaitLinkedTunnel(q.Name, 60*time.Second)
		hermesSend(up)
	default:
		return false
	}
	return true
}
